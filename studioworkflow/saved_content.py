"""Read a single saved version and compare selected script bytes and explicit instance targets."""

import contextlib
import gzip
import hashlib
from http.client import HTTPException
import io
import json
import math
from pathlib import Path
import re
import tempfile
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import unquote
from urllib.request import HTTPRedirectHandler, HTTPSHandler, build_opener
import zlib

from . import config, observer_save, packages, play_inputs, rbxl, studio
from .bridge import safe_relative


MAX_SOURCE_CHARS = 4_000_000
MAX_PLACE = 512 * 1024 * 1024
MAX_TARGETS = 32
MAX_TARGET_BYTES = 64 * 1024
MAX_TEXT = 1024
CONTEXTS = ("Legacy", "Server", "Client", "Plugin")
KINDS = {"luau": ("ModuleScript", None), "local.luau": ("LocalScript", None),
         **{name.lower() + ".luau": ("Script", i) for i, name in enumerate(CONTEXTS)}}


class Unverified(ValueError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class _ProofReader:
    """One metadata lookup per endpoint, then an unauthenticated, bounded CDN read."""

    def __init__(self):
        self.deadline = time.monotonic() + 120

    def _read(self, source, limit):
        data = io.BytesIO()
        while time.monotonic() < self.deadline:
            chunk = source.read1(min(256 * 1024, limit + 1 - data.tell()))
            if not chunk:
                return data
            if data.tell() + len(chunk) > limit:
                raise ValueError("Saved data exceeds the inspection limit")
            data.write(chunk)
        raise TimeoutError

    def _fetch(self, request, limit):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        opener = build_opener(_NoRedirect(), HTTPSHandler(context=packages.tls_context()))
        with opener.open(request, timeout=min(30, remaining)) as response:
            length = response.getheader("Content-Length")
            if response.status != 200 or length is not None and not 0 < int(length) <= limit:
                raise ValueError("Invalid response for content inspection")
            data = self._read(response, limit)
            if length is not None and int(length) != data.tell():
                raise ValueError("Incomplete response for content inspection")
        return data

    def metadata(self, request):
        def unique(pairs):
            fields = dict(pairs)
            if len(fields) != len(pairs):
                raise ValueError("Ambiguous version metadata")
            return fields

        result = json.loads(self._fetch(request, 64 * 1024).getvalue(), object_pairs_hook=unique)
        if not isinstance(result, dict) or "error" in result or result.get("errors"):
            raise ValueError("Invalid saved version metadata")
        return result

    def place(self, location):
        if (not isinstance(location, str) or len(location) > 8192
                or not re.fullmatch(r"https://(?:[a-zA-Z0-9-]+\.)*(?:rbxcdn|roblox)\.com/[!-~]+", location)):
            raise ValueError("Unsupported saved version location")
        data = self._fetch(location, MAX_PLACE)
        data.seek(0)
        if data.read(2) == b"\x1f\x8b":
            data.seek(0)
            with gzip.GzipFile(fileobj=data, mode="rb") as stream:
                return self._read(stream, MAX_PLACE).getvalue()
        return data.getvalue()


def _unread(error, version):
    """Which of the usual causes it was, without repeating a reply or an address."""
    if isinstance(error, packages.APIKeyError):
        return f"{str(error).rstrip('.')}."
    status = error.code if isinstance(error, HTTPError) else None
    if status in (401, 403):
        return f"Roblox refused the Open Cloud key ({status}). Run key-check."
    if status == 404:
        return (f"Roblox found {f'no version {version}' if version else 'no saved version'} of this place (404). Check the "
                "number and that the key can read this place.")
    if status == 429 or status is not None and status >= 500:
        return f"Roblox answered {status}. Try again later."
    if status is None and isinstance(error, (OSError, HTTPException)):
        return "Roblox did not answer. Check the network and try again."
    return "Check the version number and Open Cloud access."


def _short_text(value, limit):
    return (isinstance(value, str) and len(value) <= limit
            and not re.search(r"[\ud800-\udfff]", value) and len(value.encode()) <= limit)


def _expected(kind, value):
    if kind == "Bool":
        return type(value) is bool
    if kind == "String":
        return _short_text(value, MAX_TEXT)
    if kind == "Int32":
        return type(value) is int and -(2**31) <= value < 2**31
    # Only integers with an exact binary64 representation, including across JSON clients.
    return kind == "Float64" and type(value) is int and abs(value) < 2**53


def validate_targets(targets):
    if not isinstance(targets, list) or not 1 <= len(targets) <= MAX_TARGETS:
        raise ValueError("Use 1 to 32 saved targets")
    classes, seen = {}, set()
    segments = 0
    for index, target in enumerate(targets):
        if not isinstance(target, dict):
            raise ValueError("Each saved target must be an object")
        field = "property" if "property" in target else "attribute"
        if target.keys() != {"path", "class", field, "type", "expected"}:
            raise ValueError("Each target needs path, class, property or attribute, type and expected")
        path, cls, name = target["path"], target["class"], target[field]
        if (not isinstance(path, list) or not 1 <= len(path) <= 32
                or any(not _short_text(part, 128) or not part or part.strip() != part or not part.isprintable()
                       or re.search(r"[./\\]|~[0-9]+$", part) for part in path)
                or not _short_text(cls, 96) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", cls)
                or not _short_text(name, 100) or not re.fullmatch(r"[A-Za-z0-9_./-]+", name)):
            raise ValueError(f"Invalid saved target identity at index {index}. Use exact, separate name segments.")
        segments += len(path)
        key = (tuple(path), field, name)
        if key in seen or classes.setdefault(tuple(path), cls) != cls:
            raise ValueError("Duplicate saved target or conflicting classes")
        seen.add(key)
        if field == "property" and (target["type"] != "Bool" or not name.isidentifier()
                                    or name in ("Name", "ClassName", "Attributes", "AttributesSerialize", "Source", "Parent")):
            raise ValueError("Only stored Bool properties are comparable")
        if not _expected(target["type"], target["expected"]):
            raise ValueError("Use Bool, UTF-8 String up to 1024 bytes, Int32 or a safe integer for Float64")
    if segments > 256:
        raise ValueError("Saved targets exceed 256 total name segments")
    encoded = json.dumps(targets, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode()) > MAX_TARGET_BYTES:
        raise ValueError("Saved targets exceed 64 KiB")
    return encoded


def _segment(token, *, inventory=False):
    if inventory and token == "%00":
        return ""
    name = unquote(token, errors="strict")
    encoded = "".join(chr(b) if b in b" _-" or chr(b).isascii() and chr(b).isalnum() else f"%{b:02X}"
                      for b in name.encode())
    encoded = encoded.rstrip(" ") + "%20" * (len(encoded) - len(encoded.rstrip(" ")))
    if encoded.lower() in config.RESERVED_NAMES:
        encoded = f"%{ord(encoded[0]):02X}" + encoded[1:]
    if (not name or encoded != token
            or not inventory and (name != name.strip() or any(ord(c) < 32 or c == "." for c in name))):
        raise ValueError("Use canonical Files paths without ambiguous siblings, dotted or empty instance names")
    return name


def _target(path):
    safe_relative(path.as_posix())
    stem, _, suffix = path.name.partition(".")
    if suffix not in KINDS:
        raise ValueError("Unrecognized script extension")
    return tuple(_segment(part) for part in (*path.parent.parts, stem)), KINDS[suffix]


def _check_parents(ask, names):
    for i, name in enumerate(names[:-1], 1):
        reply = ask(".".join(names[:i]), properties=[])
        if reply.get("name") != name:
            raise Unverified("ambiguous_path")


def _saved_hash(ask, names, kind, context):
    _check_parents(ask, names)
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


def _read_instance(ask, names, group):
    _check_parents(ask, names)
    fields = list(dict.fromkeys(target.get("property", "Attributes") for target, _ in group))
    reply = ask(".".join(names), properties=fields, offset=0, max_chars=MAX_TEXT,
                decode_attributes="Attributes" in fields)
    if reply.get("name") != names[-1] or reply.get("class") != group[0][0]["class"]:
        raise Unverified("class_or_name_mismatch")
    if "stored_as" in reply or "defaults" in reply:
        raise Unverified("alias_or_default")
    try:
        rbxl.require_pages(reply, 0, MAX_TEXT)
    except RuntimeError:
        raise Unverified("invalid_pages") from None
    if reply["next_offset"] is not None or reply["pages"] or "truncated" in reply:
        raise Unverified("truncated_or_unexpected_text")
    missing = reply.get("missing", [])
    values = reply["properties"]
    if (not isinstance(missing, list) or not all(isinstance(name, str) for name in missing)
            or set(missing) & values.keys() or (set(missing) | values.keys()) != set(fields)):
        raise Unverified("inconsistent_fields")
    return reply


def _compare(reply, target):
    values = reply["properties"]
    if "property" in target:
        # Only Bool has a unique, lossless JSON representation in rbx_query::render.
        value = values.get(target["property"])
        if type(value) is not bool:
            raise Unverified("missing_or_untyped_property")
        return value is target["expected"]
    attrs = values.get("Attributes")
    if (reply.get("attribute_status") != "ok" or not isinstance(attrs, dict)
            or type(reply.get("attribute_count")) is not int or reply["attribute_count"] != len(attrs)
            or len(attrs) > 64):
        raise Unverified("attributes_unavailable")
    item = attrs.get(target["attribute"])
    if not isinstance(item, dict) or item.keys() != {"type", "value"}:
        raise Unverified("attribute_unavailable")
    kind, value = item["type"], item["value"]
    if kind == "Float64":
        if type(value) is not float or not math.isfinite(value):
            raise Unverified("invalid_attribute_number")
    elif not _expected(kind, value):
        raise Unverified("unsupported_attribute_value")
    if (kind == "String") != (target["attribute"] in reply.get("attribute_pages", {})):
        raise Unverified("invalid_attribute_page")
    return kind == target["type"] and value == target["expected"]


def _inspect_targets(ask, targets, rows):
    groups = {}
    for target, row in zip(targets, rows):
        groups.setdefault(tuple(target["path"]), []).append((target, row))
    for names, group in groups.items():
        try:
            reply = _read_instance(ask, names, group)
        except Unverified as error:
            for _, row in group:
                row.update(contained=None, reason=str(error))
            continue
        for target, row in group:
            try:
                row["contained"] = _compare(reply, target)
            except Unverified as error:
                row.update(contained=None, reason=str(error))


def _inspect_version(file, scripts, rows, targets, results):
    binary = rbxl.query_binary()
    deadline = time.monotonic() + rbxl.REQUEST_SECONDS
    stamp = play_inputs._stamp(play_inputs._inspect(file, False, "Saved copy"))
    try:
        reader = rbxl.Server(binary, rbxl.identity_of(binary), reply_limit=256 * 1024)
    except OSError as error:
        raise RuntimeError(f"Could not start rbx_query --serve ({type(error).__name__}). "
                           f"{rbxl.query_detail(binary)}") from None
    with contextlib.closing(reader):
        if not reader.ready():
            raise RuntimeError(f"rbx_query --serve {reader.startup_error}. {rbxl.query_detail(binary)}")
        prefixes = {}
        budget = 1024

        def ask(path, **options):
            nonlocal budget
            cache = options.get("properties") == []
            if cache and path in prefixes:
                return prefixes[path]
            query = dict(file=str(file), action="get", path=path, **options)
            # Before the clock moves, the subtraction can round to just above the limit.
            remaining = min(rbxl.REQUEST_SECONDS, deadline - time.monotonic())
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
                prefixes[path] = {"name": result.get("name")}
            return result

        try:
            for row, (names, (kind, context)) in zip(rows, scripts):
                try:
                    saved = _saved_hash(ask, names, kind, context)
                    row.update(saved_sha=saved, contained=saved == row["expected_sha"])
                except Unverified as error:
                    row.update(saved_sha=None, contained=None, reason=str(error))
            _inspect_targets(ask, targets, results)
        except (EOFError, TimeoutError) as error:
            # Never resume on a replacement reader or consume a late reply as the next path.
            reason = "query_timeout" if isinstance(error, TimeoutError) else "incomplete_query_response"
            for pending in rows + results:
                if "contained" not in pending:
                    pending.update(contained=None, reason=reason)
                    if "path" in pending:
                        pending["saved_sha"] = None


def verify(root, place, paths=None, *, version=None, sha256=None, targets=None):
    if targets is not None:
        validate_targets(targets)
    if paths is None and targets:
        paths = []
    elif not isinstance(paths, list) or not 1 <= len(paths) <= 32:
        raise ValueError("Saved content verification needs 1–32 --path selections")
    if version is not None and (type(version) is not int or not 1 <= version <= 2**53 - 1):
        raise ValueError("--version must be a positive safe integer")
    if sha256 is not None and (len(paths) != 1 or not isinstance(sha256, str) or not re.fullmatch("[a-fA-F0-9]{64}", sha256)):
        raise ValueError("--sha256 needs one --path and a full SHA-256 digest")
    root = Path(root).resolve()
    workspace = SimpleNamespace(root=root, config=config.read_config(root))
    if place not in workspace.config["places"]:
        raise ValueError("Unknown place")
    selected = play_inputs.script_paths(paths, place) if paths else []
    scripts = [_target(path) for path in selected]
    if sum(len(names) for names, _ in scripts) > 256:
        raise ValueError("Select fewer script paths (at most 256 instance path segments)")
    rows = [{"path": path.as_posix()} for path in selected]
    results = [{"index": i} for i in range(len(targets or []))]
    with tempfile.TemporaryDirectory(prefix="sw-verify-") as scratch:
        if sha256 is not None:
            rows[0]["expected_sha"] = sha256.lower()
        elif paths:
            files = root / "studio" / place / "Files"
            local = Path(play_inputs.snapshot_scripts(str(files), scratch, None, paths))
            for row, path in zip(rows, selected):
                digest = hashlib.sha256()
                with (local / path).open("rb") as stream:
                    while block := stream.read(256 * 1024):
                        digest.update(block)
                row.update(local_sha=digest.hexdigest(), expected_sha=digest.hexdigest())
        place_id = workspace.config["places"][place]["place_id"]
        if type(place_id) is not int or not 1 <= place_id <= config.MAX_PLACE_ID:
            raise ValueError("Invalid configured place ID")
        account = bool(rows) and not targets and not workspace.config.get("package_api_key_file")
        try:
            key = packages.read_key(workspace)
        except packages.APIKeyError as error:
            if not account:
                raise RuntimeError(f"Cannot read this saved version. {_unread(error, version)} Nothing was compared.") from None
            return _report(workspace, place, _with_account(workspace, place, version, rows), rows, results, targets)
        try:
            reader = _ProofReader()
            if version is None:
                version = studio.latest_saved_version(key, place_id, proof_reader=reader)
                if (known := observer_save.known_version(workspace, place)) and type(version) is int:
                    version = max(version, known["version"])  # A list can be behind for a moment.
            if type(version) is not int or not 1 <= version <= 2**53 - 1:
                raise ValueError
            data = studio.download_place(key, place_id, version, proof_reader=reader)
        except (OSError, ValueError, RuntimeError, KeyError, HTTPException, EOFError, zlib.error, OverflowError) as error:
            raise RuntimeError(f"Cannot read this saved version. {_unread(error, version)} Nothing was compared.") from None
        if not isinstance(data, bytes) or not data.startswith(b"<roblox") or len(data) > MAX_PLACE:
            raise ValueError("The saved version must be a place of up to 512 MiB")
        # A file name and mtime do not attest a cached version. Never replace a copy in use by Play.
        file = Path(scratch) / ("save.rbxl" if data.startswith(b"<roblox!") else "save.rbxlx")
        with file.open("xb") as stream:
            stream.write(data)
        del data, key
        try:
            _inspect_version(file, scripts, rows, targets or [], results)
        except TimeoutError:
            raise RuntimeError("Saved content verification timed out") from None
        except (OSError, ValueError):
            raise RuntimeError("Cannot inspect saved content safely. Check rbx_query and the saved version.") from None
    return _report(workspace, place, version, rows, results, targets)


def _with_account(workspace, place, version, rows):
    """Without a key: the account of Roblox Studio reads the version and answers the hash of each script."""
    if version is None:
        version = observer_save.newest_saved(workspace, place).number
    saved = observer_save.saved_hashes(workspace, place, version)

    def names(path):
        parts = path.partition(".")[0].split("/")
        return ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]

    # The reader marks the siblings of one name with a tilde, which no other name holds.
    twins = {name.rpartition("~")[0] for path in saved for name in names(path) if "~" in name.rpartition("/")[2]}
    for row in rows:
        path = row["path"]
        if path not in saved or not twins.isdisjoint(names(path)):
            row.update(saved_sha=None, contained=None, reason="ambiguous_path" if path in saved else "path_or_source_unavailable")
        else:
            row.update(saved_sha=saved[path], contained=saved[path] == row["expected_sha"])
    return version


def _report(workspace, place, version, rows, results, targets):
    for row in rows + results:
        row["version"] = version
    report = {"ok": all(row["contained"] is True for row in rows + results), "place": place, "version": version,
              "scripts": rows, "read_only": True,
              "scope": "Selected content in one saved version only. No save requested or writer identified."}
    if targets:
        report["targets"] = results
    if (known := observer_save.known_version(workspace, place)) and version < known["version"]:
        report["newer_version"] = known["version"]
        report["scope"] += f" Version {known['version']} is newer and was not compared."
    return report
