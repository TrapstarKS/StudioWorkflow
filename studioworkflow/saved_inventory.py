"""Compare a private snapshot of Files with one saved inventory read by the Studio account."""

import heapq
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace

from . import bridge, config, new_scripts, observer_save, play_inputs, saved_content


MAX_DIFFERENCES = 32
_PLAIN = re.compile(r"[A-Za-z0-9 _-]+")
_GUID = re.compile("[0-9a-f]{32}")
_DIGEST = re.compile("[0-9a-f]{64}")
_READ_ERRORS = {
    "observer_update_required", "studio_account_unavailable", "saved_versions_refused",
    "saved_version_not_listed", "saved_version_refused", "saved_download_failed",
    "saved_place_unreadable", "saved_source_unreadable", "saved_script_path_collision",
}


def _validate(scripts):
    if not isinstance(scripts, dict) or len(scripts) > play_inputs.MAX_ENTRIES:
        raise ValueError
    seen, guids = set(), set()
    for path, digest in scripts.items():
        if not isinstance(path, str) or len(path) > 1024:
            raise ValueError
        parts = bridge.safe_relative(path).split("/")
        stem, _, suffix = parts[-1].partition(".")
        name, marker, guid = stem.partition("~g")
        # Ordinals can change between snapshots. Only a distinct serialized ScriptGuid resolves a duplicate.
        if (len(parts) < 2 or parts[0] not in new_scripts.ROOTS or suffix not in saved_content.KINDS
                or marker and (not _GUID.fullmatch(guid) or guid == "0" * 32 or guid in guids)
                or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
            raise ValueError
        if marker:
            guids.add(guid)
        for part in (*parts[:-1], name):
            if not _PLAIN.fullmatch(part) or part.endswith(" ") or part.lower() in config.RESERVED_NAMES:
                saved_content._segment(part, inventory=True)
        key = bridge.path_collision_key(path)
        if key in seen:
            raise ValueError
        seen.add(key)


def _snapshot(files):
    scripts = play_inputs.script_hashes(str(files))
    _validate(scripts)
    return scripts


def _compare(local, saved):
    if not local and not saved:
        return dict(ok=False, state="unknown", reason="empty_inventories")
    paths = []
    matched = changed = 0
    if local == saved:
        matched = len(local)
    else:
        for path, digest in local.items():
            remote = saved.get(path)
            if digest == remote:
                matched += 1
            else:
                paths.append(path)
                if remote is not None:
                    changed += 1
        if matched + changed < len(saved):
            paths.extend(path for path in saved if path not in local)
    common = matched + changed
    return dict(ok=not paths, state="mismatch" if paths else "match",
                local_count=len(local), saved_count=len(saved), matched_count=matched,
                changed_count=changed, only_local_count=len(local) - common, only_saved_count=len(saved) - common,
                truncated=len(paths) > MAX_DIFFERENCES,
                differences=[dict(path=p, local_sha=local.get(p), saved_sha=saved.get(p))
                             for p in heapq.nsmallest(MAX_DIFFERENCES, paths)])


def check(args):
    place, version = args.place, args.version
    if (args.all_scripts is not True or args.studio_auth is not True
            or type(version) is not int or not 0 < version < 2**53):
        raise ValueError("Use --all-scripts with --studio-auth and a positive safe --version")
    root = Path(args.root).resolve()
    ws = SimpleNamespace(root=root, config=config.read_config(root))
    if place not in ws.config["places"]:
        raise ValueError("Unknown place")
    place_id = ws.config["places"][place]["place_id"]
    report = dict(place=place, place_id=place_id, version=version, read_only=True,
                  scope="Watched script paths and Source hashes in Files and one saved version only.")
    try:
        local = _snapshot(root / "studio" / place / "Files")
    except (OSError, ValueError, RuntimeError):
        return dict(report, ok=False, state="unknown", reason="local_inventory_unverified")
    try:
        data = observer_save._ask_versions(ws, place, "--version", str(version))
        if (not isinstance(data, dict) or "error" in data
                or type(data.get("place_id")) is not int or data["place_id"] != place_id
                or type(data.get("version")) is not int or data["version"] != version):
            raise ValueError
        saved = data["scripts"]
        _validate(saved)
    except observer_save._Blocked as error:
        code = str(error)
        reason = code if code in _READ_ERRORS else "saved_inventory_unavailable"
        return dict(report, ok=False, state="unknown", reason=reason)
    except subprocess.TimeoutExpired:
        return dict(report, ok=False, state="unknown", reason="saved_inventory_timeout")
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, TypeError, KeyError, AttributeError):
        return dict(report, ok=False, state="unknown", reason="saved_inventory_unverified")
    return {**report, **_compare(local, saved)}
