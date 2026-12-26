"""Locating the Rust binaries. tools/ and core/ build from public crates; tc/ needs the private kiustudio engine.

A machine that changed CARGO_TARGET_DIR has builds in both places, so pick the newest rather than the first found."""

from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import time
import warnings

from . import prebuilt

REPOSITORY = Path(__file__).resolve().parent.parent
OVERRIDES = {
    "studioworkflow-tc": "STUDIOWORKFLOW_TC",
    "play_test": "STUDIOWORKFLOW_PLAY_TEST",
    "rbx_query": "STUDIOWORKFLOW_RBX_QUERY",
    "luau_check": "STUDIOWORKFLOW_LUAU_CHECK",
    "sw_core": "STUDIOWORKFLOW_CORE",
}
CRATES = {
    "studioworkflow-tc": "tc",
    "play_test": "tc",
    "rbx_query": "tools",
    "luau_check": "tools",
    "sw_core": "core",
}
PRIVATE_ENGINE = ("tc/ builds only with read access to kiustudio, a private repository; without it, work through "
                  "Roblox Studio with the plugin (file sync, check_syntax and rbxl_query do not use this binary)")
# Names the checkout our last build came from. cargo does not touch a binary whose sources did not change, so its
# mtime alone would keep looking older than the checkout.
STAMP = ".studioworkflow-built"
TC_TOOLS = ("play_test", "studioworkflow-tc")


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
    folders = [root / crate / "target" for crate in ("tc", "tools", "core")]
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


def _source(repository):
    tc = Path(repository or REPOSITORY) / "tc"
    digest = hashlib.sha256()
    latest = 0
    for pattern in ("Cargo.toml", "Cargo.lock", "build.rs", "src/**/*.rs", "src/**/*.luau"):
        for path in sorted(tc.glob(pattern)):
            info = path.stat()
            latest = max(latest, info.st_mtime_ns)
            digest.update(path.relative_to(tc).as_posix().encode() + b"\0")
            if not stat.S_ISREG(info.st_mode) or info.st_size > prebuilt.MEMBER_LIMIT:
                raise ValueError("Invalid source file")
            with path.open("rb") as stream:
                digest.update(hashlib.file_digest(stream, "sha256").digest())
    return (digest.hexdigest(), latest) if latest else (None, None)


def _receipt(path):
    marker = path.parent / STAMP
    try:
        info = marker.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
            return {}, 0
        data = marker.read_text(encoding="utf-8").strip()
        record = json.loads(data) if data.startswith("{") else {"checkout": data}
        if isinstance(record, dict) and isinstance(record.get("files", {}), dict):
            return record, info.st_mtime
    except (OSError, ValueError, RecursionError):
        pass
    return {}, 0


def checked(path, repository=None):
    """Legacy checkout stamps apply only to the observer. New stamps identify each output."""
    path = Path(path)
    receipt, mtime = _receipt(path)
    if receipt.get("checkout") != checkout(repository):
        return 0.0
    if "files" not in receipt:
        return mtime if path.name == file_name("studioworkflow-tc") else 0.0
    try:
        if receipt["files"].get(path.name) == prebuilt.probe_hash(path, path.stat()):
            return mtime
    except (OSError, ValueError):
        pass
    return 0.0


def stamp(repository=None):
    folder = build_folder(repository)
    try:
        files = {}
        for name in TC_TOOLS:
            path = folder / file_name(name)
            if path.is_file():
                files[path.name] = prebuilt.probe_hash(path, path.stat())
        record = {"checkout": checkout(repository), "source": _source(repository)[0], "files": files}
        from .bridge import atomic_write
        atomic_write(folder / STAMP, json.dumps(record) + "\n")
    except (OSError, ValueError):
        pass


def build_hint(repository=None, binary=None):
    crate = CRATES.get(binary, "tc")
    manifest = Path(repository or REPOSITORY) / crate / "Cargo.toml"
    only = f" --bin {binary}" if binary else ""
    return (f'run: cargo build --locked --release -j 1 --manifest-path "{manifest}"{only} '
            f"(builds into {build_folder(repository, crate)})")


def _resolve(name, repository, search, *, fresh, root=None, verified=None):
    variable = OVERRIDES[name]
    override = os.environ.get(variable)
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise RuntimeError(f"Set {variable} to an absolute path to the executable or unset it for automatic discovery.")
        return path, "override"
    if root is not None and name == "play_test":
        from .playtest import workspace_binary
        staged = workspace_binary(root)
        if staged.is_file():
            return staged, "workspace"
    if verified is None:
        packaged = prebuilt.installed(file_name(name), fresh=fresh)
    else:
        packaged = prebuilt.installed(file_name(name), fresh=fresh, verified=verified)
    if packaged:
        return packaged, "prebuilt"
    found = built(name, repository)
    if found:
        return found[0], "cargo"
    # shutil.which may implicitly consider the current directory on Windows.
    found = (on_path if search is shutil.which else search)(file_name(name))
    return (Path(found), "path") if found else (None, "missing")


def cargo_binary(name, repository=None, search=on_path, hint=None, *, verified=None):
    path, origin = _resolve(name, repository, search, fresh=True, verified=verified)
    if path:
        if name == "rbx_query" and origin == "cargo":
            try:
                reason = _query_warning(path, repository or REPOSITORY, path.stat())
            except (OSError, ValueError):
                reason = None
            if reason:
                warnings.warn(f"Possibly outdated rbx_query ({reason}). {query_detail(path, origin)}", RuntimeWarning)
        return path
    needs = f". {PRIVATE_ENGINE}" if CRATES[name] == "tc" else ""
    setup = ""
    if prebuilt.host_target():
        setup = "Run python -m studioworkflow.prebuilt in the setup venv for available tools. "
    raise RuntimeError(f"{name} is not built; {setup}{hint or build_hint(repository, name)}{needs}")


def core_binary(repository=None):
    """(path, source) of sw_core, or (None, "missing"): it is optional and the Python bridge does its work without it.
    A copy that fails verification raises RuntimeError like any other tool, so damage is never read as absence."""
    return _resolve("sw_core", repository, on_path, fresh=True)


def _freshness(name, path, origin, digest, mtime, source, latest):
    if origin == "prebuilt":
        return False, "verified_package"
    filename = file_name(name)
    target = prebuilt.host_target()
    if os.environ.get(prebuilt.MANIFEST_ENV):
        try:
            local = prebuilt.selected(target)
        except (OSError, ValueError, RecursionError):
            local = None
        if local and (local.files or {}).get(filename) == digest:
            return False, "release_hash"
    versions = {version for (version, platform), release in prebuilt.RELEASES.items()
                if platform == target and (release.files or {}).get(filename) == digest}
    if prebuilt.__version__ in versions:
        return False, "release_hash"
    if versions:
        return True, "older_release"
    if origin == "workspace":
        pinned = prebuilt.RELEASES.get((prebuilt.__version__, target))
        if pinned and (pinned.files or {}).get(filename):
            return True, "workspace_mismatch"
    if origin == "cargo" and name in TC_TOOLS:
        receipt, stamped = _receipt(path)
        if receipt and receipt.get("checkout") != checkout():
            return True, "other_checkout"
        if "files" in receipt:
            if receipt["files"].get(filename) != digest:
                return True, "changed_output"
            if source:
                return (False, "build_stamp") if receipt.get("source") == source else (True, "changed_source")
        elif name == "studioworkflow-tc":
            mtime = max(mtime, int(stamped * 1e9))
    if latest is None:
        return None, "unknown_version"
    return latest > mtime, "source_mtime"


def _status(name, root, source, latest):
    row = {"path": None, "source": None, "stale": None, "available": False}
    try:
        path, origin = _resolve(name, REPOSITORY, on_path, fresh=False, root=root)
        row["source"] = origin
        if not path:
            return dict(row, reason="missing")
        row["path"] = str(path)
        info = path.stat()
        row.update(mtime=info.st_mtime, age_seconds=max(0, int(time.time() - info.st_mtime)))
        digest = prebuilt.probe_hash(path, info)
        stale, reason = _freshness(name, path, origin, digest, info.st_mtime_ns, source, latest)
        if origin == "workspace" and stale is not False:
            row["action"] = (f"Workspace copy {path} takes precedence. Finish all Play runs and, after approval, "
                             "use update with binaries=true and confirm=true to back it up and install the pinned copy.")
        if source and origin != "prebuilt":
            row.update(source_fingerprint=source, source_mtime=latest / 1e9)
        executable = os.access(path, os.X_OK)
        return dict(row, available=executable, sha256=digest, stale=stale,
                    reason=reason if executable else "not_executable")
    except RuntimeError:
        if os.environ.get(OVERRIDES[name]):
            return dict(row, source="override", reason="invalid_override")
        return dict(row, source="prebuilt", reason="verification_failed")
    except (OSError, ValueError):
        return dict(row, reason="unreadable")


def binary_status(root=None) -> dict:
    """Inspect both tc executables without launching anything. Pass root for workspace-specific Play."""
    try:
        source, latest = _source(REPOSITORY)
    except (OSError, ValueError):
        source, latest = None, None
    return {name: _status(name, root, source, latest) for name in TC_TOOLS}


def _tools_mtime(repository):
    tools = Path(repository) / "tools"
    return max((path.stat().st_mtime_ns for pattern in ("Cargo.toml", "Cargo.lock", "build.rs", "src/**/*.rs")
                for path in tools.glob(pattern)), default=None)


@lru_cache(maxsize=8)
def _query_warning(path, repository, info):
    # Keep source discovery off the hot path for repeated queries. doctor always checks again.
    stale, reason = _freshness("rbx_query", path, "cargo", prebuilt.probe_hash(path, info),
                               info.st_mtime_ns, None, _tools_mtime(repository))
    if stale:
        return reason
    if stale is None and path.parent == Path(repository) / "tc/target/release":
        return "legacy target, unknown version"
    return None


def query_status():
    """Inspect the offline reader used by this interpreter without starting it."""
    try:
        latest = _tools_mtime(REPOSITORY)
    except OSError:
        latest = None
    row = _status("rbx_query", None, None, latest)
    row["python"] = sys.executable
    if row["stale"] is not False or not row["available"]:
        row["action"] = _query_fix(row["source"])
    return row


def _query_fix(origin):
    if origin == "override":
        return "Check STUDIOWORKFLOW_RBX_QUERY or unset it for automatic discovery."
    return "Use the setup venv's Python with matching tools or rebuild rbx_query from tools/."


def query_detail(binary, origin=None):
    path = Path(binary)
    if not origin:
        status = query_status()
        origin = status["source"] if status["path"] == str(path) else "unknown"
    try:
        modified = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(path.stat().st_mtime))
    except (OSError, OverflowError, ValueError):
        modified = "unknown"
    return f"Selected {path} ({origin}, modified {modified}). Python {sys.executable}. {_query_fix(origin)}"
