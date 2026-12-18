"""Compare selected script snapshots with one specific Open Cloud save, independently of the bridge."""

import contextlib
import hashlib
from pathlib import Path
import re
import tempfile
import time
from types import SimpleNamespace
from urllib.parse import unquote

from . import config, packages, play_inputs, rbxl, studio
from .bridge import safe_relative


MAX_SOURCE_CHARS = 4_000_000
MAX_PLACE = 512 * 1024 * 1024
CONTEXTS = ("Legacy", "Server", "Client", "Plugin")
KINDS = {"luau": ("ModuleScript", None), "local.luau": ("LocalScript", None),
         **{name.lower() + ".luau": ("Script", i) for i, name in enumerate(CONTEXTS)}}


class Unverified(ValueError):
    pass


def _segment(token):
    name = unquote(token, errors="strict")
    encoded = "".join(chr(b) if b in b" _-" or chr(b).isascii() and chr(b).isalnum() else f"%{b:02X}"
                      for b in name.encode())
    encoded = encoded.rstrip(" ") + "%20" * (len(encoded) - len(encoded.rstrip(" ")))
    if encoded.lower() in config.RESERVED_NAMES:
        encoded = f"%{ord(encoded[0]):02X}" + encoded[1:]
    if not name or encoded != token or name != name.strip() or any(ord(c) < 32 or c == "." for c in name):
        raise ValueError("Use canonical Files paths without ambiguous siblings, dotted or empty instance names")
    return name


def _target(path):
    safe_relative(path.as_posix())
    stem, _, suffix = path.name.partition(".")
    if suffix not in KINDS:
        raise ValueError("Unrecognized script extension")
    return tuple(_segment(part) for part in (*path.parent.parts, stem)), KINDS[suffix]


def _saved_hash(ask, names, kind, context):
    for i, name in enumerate(names[:-1], 1):
        reply = ask(".".join(names[:i]), properties=[])
        if reply.get("name") != name:
            raise Unverified("ambiguous_path")
    path = ".".join(names)
    properties = ["Source"] if context is None else ["Source", "RunContext"]
    digest = hashlib.sha256()
    offset, length = 0, None
    while True:
        result = ask(path, properties=properties, offset=offset, max_chars=rbxl.MAX_CHARS)
        if result.get("name") != names[-1] or result.get("class") != kind:
            raise Unverified("class_or_name_mismatch")
        total = result.get("source_length")
        if type(total) is not int or not 0 <= total <= MAX_SOURCE_CHARS:
            raise Unverified("source_length_unavailable_or_excessive")
        if length is not None and total != length:
            raise Unverified("inconsistent_length")
        length = total
        try:
            rbxl.require_pages(result, offset, rbxl.MAX_CHARS)
        except RuntimeError:
            raise Unverified("incomplete_page_or_old_rbx_query") from None
        page = result["pages"].get("Source")
        if not page or page["total_chars"] != length:
            raise Unverified("inconsistent_source_page")
        if context is not None:
            # The native path mapper uses Legacy when RunContext is absent.
            actual = result["properties"].get("RunContext", 0)
            if actual != f"Enum.RunContext.{CONTEXTS[context]}" and not (type(actual) is int and actual == context):
                raise Unverified("run_context_mismatch")
        digest.update(result["properties"]["Source"].encode("utf-8"))
        offset += page["returned_chars"]
        if offset == length:
            return digest.hexdigest()


def _inspect_version(file, targets, rows):
    binary = rbxl.query_binary()
    deadline = time.monotonic() + rbxl.REQUEST_SECONDS
    stamp = play_inputs._stamp(play_inputs._inspect(file, False, "Saved copy"))
    with contextlib.closing(rbxl.Server(binary, rbxl.identity_of(binary), reply_limit=256 * 1024)) as reader:
        if not reader.ready():
            raise RuntimeError("Saved content verification requires rbx_query with --serve support")
        prefixes = {}
        budget = 1024

        def ask(path, **options):
            nonlocal budget
            cache = options.get("properties") == []
            if cache and path in prefixes:
                return prefixes[path]
            query = dict(file=str(file), action="get", path=path, **options)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if budget <= 0:
                raise Unverified("query_budget_exceeded")
            budget -= 1
            result = reader.ask(query, timeout=remaining)
            if play_inputs._stamp(play_inputs._inspect(file, False, "Saved copy")) != stamp:
                raise ValueError("Saved copy changed during inspection")
            if not isinstance(result, dict):
                raise EOFError
            if "error" in result:
                raise Unverified("path_or_source_unavailable")
            if any(result.get(key) != query[key] for key in ("file", "action", "path")):
                raise Unverified("invalid_query_result")
            if result.get("ambiguous", False) is not False:
                raise Unverified("ambiguous_path")
            if cache:
                prefixes[path] = result
            return result

        for row, (names, (kind, context)) in zip(rows, targets):
            try:
                saved = _saved_hash(ask, names, kind, context)
                row.update(saved_sha=saved, contained=saved == row["expected_sha"])
            except Unverified as error:
                row.update(saved_sha=None, contained=None, reason=str(error))
            except (EOFError, TimeoutError) as error:
                # Never resume on a replacement reader or consume a late reply as the next path.
                reason = "query_timeout" if isinstance(error, TimeoutError) else "incomplete_query_response"
                for pending in rows:
                    if "contained" not in pending:
                        pending.update(saved_sha=None, contained=None, reason=reason)
                break


def verify(root, place, paths, *, version=None, sha256=None):
    if not isinstance(paths, list) or not 1 <= len(paths) <= 32:
        raise ValueError("Saved content verification needs 1–32 --path selections")
    if version is not None and (type(version) is not int or not 1 <= version <= 2**53 - 1):
        raise ValueError("--version must be a positive safe integer")
    if sha256 is not None and (len(paths) != 1 or not isinstance(sha256, str) or not re.fullmatch("[a-fA-F0-9]{64}", sha256)):
        raise ValueError("--sha256 needs one --path and a full SHA-256 digest")
    root = Path(root).resolve()
    workspace = SimpleNamespace(root=root, config=config.read_config(root))
    if place not in workspace.config["places"]:
        raise ValueError("Unknown place")
    selected = play_inputs.script_paths(paths, place)
    targets = [_target(path) for path in selected]
    if sum(len(names) for names, _ in targets) > 256:
        raise ValueError("Select fewer script paths (at most 256 instance path segments)")
    rows = [{"path": path.as_posix()} for path in selected]
    with tempfile.TemporaryDirectory(prefix="sw-verify-") as scratch:
        if sha256 is None:
            files = root / "studio" / place / "Files"
            local = Path(play_inputs.snapshot_scripts(str(files), scratch, None, paths))
            for row, path in zip(rows, selected):
                digest = hashlib.sha256()
                with (local / path).open("rb") as stream:
                    while block := stream.read(256 * 1024):
                        digest.update(block)
                row.update(local_sha=digest.hexdigest(), expected_sha=digest.hexdigest())
        else:
            rows[0]["expected_sha"] = sha256.lower()
        place_id = workspace.config["places"][place]["place_id"]
        try:
            key = packages.read_key(workspace)
            if version is None:
                version = studio.latest_saved_version(key, place_id)
            if type(version) is not int or not 1 <= version <= 2**53 - 1:
                raise ValueError
            data = studio.download_place(key, place_id, version)
        except (OSError, ValueError, RuntimeError, KeyError):
            raise RuntimeError("Cannot read this saved version. Check the version number and Open Cloud access.") from None
        if not data.startswith(b"<roblox") or len(data) > MAX_PLACE:
            raise ValueError("The saved version must be a place of up to 512 MiB")
        # A file name and mtime do not attest a cached version. Never replace a copy in use by Play.
        file = Path(scratch) / ("save.rbxl" if data.startswith(b"<roblox!") else "save.rbxlx")
        with file.open("xb") as stream:
            stream.write(data)
        del data, key
        try:
            _inspect_version(file, targets, rows)
        except TimeoutError:
            raise RuntimeError("Saved content verification timed out") from None
        except (OSError, ValueError):
            raise RuntimeError("Cannot inspect the saved scripts safely. Check rbx_query and the saved version.") from None
    for row in rows:
        row["version"] = version
    return {"ok": all(row["contained"] is True for row in rows), "place": place, "version": version,
            "scripts": rows, "scope": "Selected script Source bytes at the requested save and local snapshot only."}
