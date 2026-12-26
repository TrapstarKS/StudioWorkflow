"""Publish Studio package copies as new asset versions through the Open Cloud Assets API."""

from __future__ import annotations

import json
import os
from pathlib import Path
import glob
import hashlib
from http.client import HTTPException
import re
import secrets
import shutil
import sqlite3
import subprocess
import ssl
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request

from .bridge import digest, read_text
from .cloud_http import READ_PAUSES, stop_if_cancelled, urlopen

ASSETS_API = "https://apis.roblox.com/assets/v1"
OPERATION_TIMEOUT_SECONDS = 90
RECORD_TIMEOUT_SECONDS = 120
LOST = "It may have been done: read back what it changes before sending it again."
VERSION_LOST = "The version may be live: read the versions of the package before publishing it again."
PACKAGE_LOST = "The package may exist: look for it in the creator's inventory before creating it again."
ELSEWHERE = "Someone published from elsewhere, or a publish from here went live after its answer was lost."


def package_scripts(workspace, place):
    with workspace.connect() as connection:
        rows = connection.execute("SELECT path,hash,source,metadata FROM scripts WHERE place=? ORDER BY path", (place,)).fetchall()
    packages = {}
    for row in rows:
        package = json.loads(row["metadata"]).get("package")
        if not isinstance(package, dict) or not package.get("id"):
            continue
        entry = packages.setdefault(package["id"], {"package_id": package["id"], "root": package.get("root"), "scripts": {}})
        entry["scripts"][row["path"]] = {"hash": row["hash"], "source": row["source"]}
    return packages


def last_publish(connection, package_id):
    return connection.execute("SELECT * FROM package_publishes WHERE package_id=? ORDER BY revision DESC LIMIT 1",
                              (package_id,)).fetchone()


def list_packages(workspace, place):
    packages = package_scripts(workspace, place)
    with workspace.connect() as connection:
        published = {package_id: last_publish(connection, package_id) for package_id in packages}
    return {"place": place, "owner": workspace.config.get("package_owner"), "packages": [
        {"package_id": package_id, "root": entry["root"], "scripts": len(entry["scripts"]),
         "last_published_revision": published[package_id]["revision"] if published[package_id] else None}
        for package_id, entry in sorted(packages.items(), key=lambda item: item[1]["root"] or "")
    ]}


def resolve(packages, selector):
    if selector in packages:
        return packages[selector]
    matches = [entry for entry in packages.values()
               if entry["root"] == selector or (entry["root"] or "").rsplit("/", 1)[-1] == selector]
    if len(matches) != 1:
        raise ValueError("Unknown or ambiguous package; use a package ID or root from the packages command")
    return matches[0]


class APIKeyError(ValueError):
    pass


def read_key(workspace):
    configured = workspace.config.get("package_api_key_file")
    if not configured:
        raise APIKeyError("Set package_api_key_file with init --package-key-file PATH")
    path = Path(configured).expanduser()
    if not path.is_file():
        raise APIKeyError(f"API key file not found: {path}")
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise APIKeyError(f"API key file must be private; run chmod 600 {path}")
    key = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    if not key:
        raise APIKeyError(f"API key file is empty: {path}")
    if not key.isascii() or not key.isprintable() or " " in key:  # http.client would refuse it and quote it whole
        raise APIKeyError(f"API key file must hold one key and nothing else, as UTF-8 text: {path}")
    return key


def request_export(workspace, place, package_id, wait, source="place", calls=None):
    export_id = secrets.token_hex(16)
    with workspace.connect() as connection:
        connection.execute("INSERT INTO package_exports(id,place,package_id,state,created,source) VALUES(?,?,?,'requested',?,?)",
                           (export_id, place, package_id, time.time(), source))
    deadline = time.monotonic() + wait
    while True:
        with workspace.connect() as connection:
            export = connection.execute("SELECT * FROM package_exports WHERE id=?", (export_id,)).fetchone()
            if export["state"] == "done":
                return dict(export)
            if export["state"] == "failed":
                raise ValueError("Studio could not export the package: " + export["detail"])
            late, cancelled = time.monotonic() >= deadline, calls is not None and calls.gave_up()
            if late or cancelled:
                connection.execute("UPDATE package_exports SET state='failed',completed=?,detail=? WHERE id=? AND state='requested'",
                                   (time.time(), "Cancelled" if cancelled else "Export request timed out", export_id))
        stop_if_cancelled(calls)
        if late:
            raise ValueError("Studio did not export the package in time; open the place in Edit mode with the bridge running")
        time.sleep(0.25)


def tls_context():
    context = ssl.create_default_context()
    # python.org macOS builds ship without CA certificates until "Install Certificates" runs
    if not context.get_ca_certs() and Path("/etc/ssl/cert.pem").is_file():
        context.load_verify_locations("/etc/ssl/cert.pem")
    return context


class CloudError(RuntimeError):
    def __init__(self, status=None):
        self.status = status
        self.retryable = status is None or status in (408, 429) or status >= 500
        self.code = ("cloud_unreachable" if status is None else "key_rejected" if status in (401, 403)
                     else "cloud_rate_limited" if status == 429 else "cloud_http_error")
        super().__init__("Roblox Assets API is unreachable" if status is None else
                         f"Roblox Assets API returned {status}")


class LostWrite(CloudError):
    """A write that Roblox may have done, without an answer that says so. `lost` names what to read before another."""
    def __init__(self, why, lost, status=None):
        super().__init__(status)
        self.args = (f"{why}. {lost}",)
        self.code, self.retryable = "delivery_unknown", False
        self.details = {"code": self.code, "action": "Read back what it changes. Do not repeat it before that."}


def call(request, *, timeout=60, lost=LOST, bad_request=None):
    """A read without an answer is asked again while `timeout` lasts. Anything else is sent once, and without a clear
    answer it is a LostWrite. lost=None is for a POST that changes nothing. bad_request can recognize a
    specific HTTP 400 reply and return a CloudError with a fixed, local message."""
    deadline = time.monotonic() + timeout
    writes = request.get_method() != "GET" and lost is not None
    pauses = iter(READ_PAUSES if request.get_method() == "GET" else ())
    left = timeout
    while True:
        try:
            with urlopen(request, timeout=left, context=tls_context()) as response:
                raw = response.read()
            try:
                return json.loads(raw)
            except (ValueError, RecursionError):
                if not writes:
                    raise
                raise LostWrite("Roblox answered with something else than JSON", lost) from None
        except HTTPError as error:
            failure = CloudError(error.code)
            try:
                if error.code == 400 and bad_request is not None:
                    body = error.read(8193)
                    if len(body) <= 8192:
                        failure = bad_request(body) or failure
            except (OSError, HTTPException, ValueError, RecursionError):
                pass  # An unreadable explanation does not change the refusal.
            finally:
                error.close()
        except (URLError, OSError, HTTPException):
            failure = CloudError()
        if writes and (failure.status is None or failure.status < 400 or failure.status == 408 or failure.status >= 500):
            raise LostWrite(str(failure), lost, failure.status) from None
        pause = next(pauses, None)
        left = deadline - time.monotonic() - (pause or 0)
        if pause is None or left <= 0 or failure.status is not None and failure.status < 500:
            raise failure from None
        time.sleep(pause)


def latest_version(key, package_id):
    listing = call(Request(f"{ASSETS_API}/assets/{package_id}/versions?maxPageSize=1", headers={"x-api-key": key}))
    versions = listing.get("assetVersions") or []
    return int(versions[0]["path"].rsplit("/", 1)[-1]) if versions else None


def check_base(key, package_id, export, previous):
    base = export["base_version"]
    if base is None:
        raise ValueError("Studio did not report which package version this copy is based on; update the plugin")
    latest = latest_version(key, package_id)
    accepted = {base} | ({previous["revision"]} if previous else set())
    if latest is not None and latest not in accepted:
        raise ValueError(f"Roblox already has version {latest} of this package, but this copy is based on version {base}. "
                         f"{ELSEWHERE} Get the latest version in Studio and compare it. Redo the edit only if it lacks it, "
                         "then publish")
    return latest


def submit(key, url, method, request_field, filename, data, *, wanted, lost=LOST):
    """The response of the operation, which holds `wanted` as a number. Once Roblox took the request, every other end
    names the operation, because the version can be live."""
    boundary = secrets.token_hex(16)
    content_type = "model/x-rbxmx" if filename.endswith(".rbxmx") else "model/x-rbxm"
    body = b"".join([
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"request\"\r\n\r\n{json.dumps(request_field)}\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"fileContent\"; filename=\"{filename}\"\r\n"
        f"Content-Type: {content_type}\r\n\r\n".encode(),
        data,
        f"\r\n--{boundary}--\r\n".encode(),
    ])
    operation = call(Request(url, data=body, method=method, headers={
        "x-api-key": key, "Content-Type": f"multipart/form-data; boundary={boundary}"}), lost=lost)
    operation_id = None

    def unsure(why):
        return LostWrite(f"Roblox took the package (operation {operation_id or 'without an ID'}), but {why}", lost)

    deadline = time.monotonic() + OPERATION_TIMEOUT_SECONDS
    while True:
        if not isinstance(operation, dict):
            raise unsure("its answer could not be understood")
        operation_id = operation_id or operation.get("operationId") or str(operation.get("path") or "").rsplit("/", 1)[-1]
        if operation.get("done"):
            break
        if not operation_id:
            raise unsure("there is nothing to follow it by")
        if time.monotonic() >= deadline:
            raise unsure(f"it was still being processed after {OPERATION_TIMEOUT_SECONDS} s")
        time.sleep(2)
        try:
            operation = call(Request(f"{ASSETS_API}/operations/{operation_id}", headers={"x-api-key": key}))
        except (CloudError, ValueError) as error:
            raise unsure(f"its end could not be read ({error})") from None
    if operation.get("error"):
        raise RuntimeError("Roblox rejected the package: " + json.dumps(operation["error"])[:300])
    response = operation.get("response")
    if not isinstance(response, dict) or not re.fullmatch(r"[0-9]+", str(response.get(wanted))):
        raise unsure(f"its answer has no {wanted}")
    return response


def upload(key, package_id, data):
    response = submit(key, f"{ASSETS_API}/assets/{package_id}", "PATCH", {"assetId": package_id}, f"{package_id}.rbxm", data,
                      wanted="revisionId", lost=VERSION_LOST)
    return int(response["revisionId"])


def create(workspace, file, name, *, group=None, user=None, description="", confirm=False):
    path = Path(file).expanduser()
    if path.suffix not in (".rbxm", ".rbxmx") or not path.is_file():
        raise ValueError("Pass an existing .rbxm or .rbxmx file")
    data = path.read_bytes()
    if not data.startswith(b"<roblox"):
        raise ValueError("Not a Roblox model file")
    if bool(group) == bool(user):
        raise ValueError("Pass exactly one of --group or --user as the package creator")
    creator = {"groupId": str(group)} if group else {"userId": str(user)}
    request_field = {"assetType": "Model", "displayName": name, "description": description,
                     "creationContext": {"creator": creator}}
    result = {"file": str(path), "bytes": len(data), "name": name, "creator": creator}
    if confirm is not True:
        return {**result, "state": "dry_run", "next": "repeat with --confirm to create the package"}
    response = submit(read_key(workspace), f"{ASSETS_API}/assets", "POST", request_field, path.name, data,
                      wanted="assetId", lost=PACKAGE_LOST)
    package_id = str(response["assetId"])
    revision = int(response.get("revisionId") or 1)
    cached = keep(workspace, package_id, revision, data) if path.suffix == ".rbxm" else {}
    return {**result, "state": "created", "package_id": package_id, "revision": revision, **cached,
            "note": "Insert it into each place from Studio (Toolbox or insert_asset) to get a PackageLink; enable AutoUpdate on the copies"}


def record_publish(workspace, row):
    # The version is already live; losing this row would make the next publish look foreign.
    deadline = time.monotonic() + RECORD_TIMEOUT_SECONDS
    while True:
        try:
            with workspace.connect() as connection:
                connection.execute("INSERT OR REPLACE INTO package_publishes VALUES(?,?,?,?,?,?)", row)
            return
        except sqlite3.OperationalError as error:
            if "locked" not in str(error) or time.monotonic() >= deadline:
                raise RuntimeError(f"Published revision {row[1]} but could not record it locally: {error}") from error
            time.sleep(1)


def publish(workspace, place, selector, *, confirm=False, wait=60, calls=None):
    owner = workspace.config.get("package_owner")
    if owner and place != owner:
        raise ValueError(f"Publish packages from the owner place '{owner}'")
    scripted = package_scripts(workspace, place)
    if str(selector).isdigit() and str(selector) not in scripted:
        # Script-less packages (models, maps) are not in the script index, but Studio still exports them by ID.
        package = {"package_id": str(selector), "root": None, "scripts": {}}
    else:
        package = resolve(scripted, selector)
    package_id = package["package_id"]
    unsynced = [path for path, item in package["scripts"].items()
                if read_text(workspace.work_file(place, path)) != item["source"]]
    if unsynced:
        raise ValueError("Local edits have not reached Studio yet: " + ", ".join(unsynced[:5]))
    manifest = {path: item["hash"] for path, item in package["scripts"].items()}
    with workspace.connect() as connection:
        workspace.require_ready(connection, place)
        previous = last_publish(connection, package_id)
    result = {"package_id": package_id, "root": package["root"], "scripts": len(manifest),
              "previous_revision": previous["revision"] if previous else None}
    if previous:
        before = json.loads(previous["manifest"])
        result["changed"] = sorted(path for path in manifest if path in before and before[path] != manifest[path])
        result["added"] = sorted(path for path in manifest if path not in before)
        result["removed"] = sorted(path for path in before if path not in manifest)
    else:
        result["note"] = "First publish through StudioWorkflow; no earlier manifest to compare"
    if confirm is not True:
        return {**result, "state": "dry_run",
                "next": f"package-publish --place {place} --package {package_id} --confirm"}
    key = read_key(workspace)
    export = request_export(workspace, place, package_id, wait, calls=calls)
    if previous and previous["sha256"] == export["sha256"]:
        return {**result, "state": "unchanged", "revision": previous["revision"]}
    check_base(key, package_id, export, previous)
    data = Path(export["file"]).read_bytes()
    stop_if_cancelled(calls)
    revision = upload(key, package_id, data)
    record_publish(workspace, (package_id, revision, place, export["sha256"], json.dumps(manifest, sort_keys=True), time.time()))
    return {**result, "state": "published", "revision": revision, **keep(workspace, package_id, revision, data),
            "note": "Places pick up the new version in Studio through PackageLink auto-update; live servers change only when a place is published"}


def ensure_cache_table(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS package_cache (
        package_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, file TEXT NOT NULL, sha256 TEXT NOT NULL, at REAL NOT NULL)""")


def cached_package(workspace, package_id):
    with workspace.connect() as connection:
        ensure_cache_table(connection)
        row = connection.execute("SELECT * FROM package_cache WHERE package_id=?", (package_id,)).fetchone()
    return dict(row) if row else None


def store_cache(workspace, package_id, revision, data):
    sha = hashlib.sha256(data).hexdigest()
    output = workspace.state / "packages" / package_id / f"{sha}.rbxm"
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not output.exists():
        output.write_bytes(data)
        output.chmod(0o600)
    row = (package_id, revision, str(output), sha, time.time())
    deadline = time.monotonic() + RECORD_TIMEOUT_SECONDS
    while True:
        try:
            with workspace.connect() as connection:
                ensure_cache_table(connection)
                connection.execute("INSERT OR REPLACE INTO package_cache VALUES(?,?,?,?,?)", row)
            return {"revision": revision, "file": str(output), "sha256": sha}
        except sqlite3.OperationalError as error:
            if "locked" not in str(error) or time.monotonic() >= deadline:
                raise
            time.sleep(1)


def keep(workspace, package_id, revision, data):
    """The version is already live: a cache that cannot be written is told, and never fails the call."""
    try:
        store_cache(workspace, package_id, revision, data)
        return {}
    except (OSError, sqlite3.Error) as error:
        return {"cache_error": f"Live as revision {revision}, but its local copy could not be kept: {error}"}


def refresh(workspace, place, selector, *, wait=60):
    """Needs Studio open. The published version becomes the base for offline edits."""
    package = resolve(package_scripts(workspace, place), selector)
    package_id = package["package_id"]
    key = read_key(workspace)
    before = latest_version(key, package_id)
    export = request_export(workspace, place, package_id, wait, source="published")
    after = latest_version(key, package_id)
    if before != after:
        raise RuntimeError(f"Package {package_id} changed from version {before} to {after} while downloading; run refresh again")
    stored = store_cache(workspace, package_id, after, Path(export["file"]).read_bytes())
    return {"package_id": package_id, "root": package["root"], "state": "cached", **stored}


def find_lune(workspace):
    configured = workspace.config.get("lune_path")
    candidates = [configured] if configured else []
    candidates.append(shutil.which("lune"))
    candidates += sorted(glob.glob(str(Path("~/.aftman/tool-storage/lune-org/lune/*/lune").expanduser())), reverse=True)
    candidates += sorted(glob.glob(str(Path("~/.rokit/tool-storage/lune-org/lune/*/lune").expanduser())), reverse=True)
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise ValueError("Lune is required for offline package publishing; install it or set lune_path in studio-workflow.json")


def apply_sources(workspace, rbxm, package, sources, output=None):
    prefix = package["root"].rsplit("/", 1)[0] if "/" in package["root"] else ""
    sources_file = workspace.state / "packages" / f"sources-{secrets.token_hex(8)}.json"
    sources_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    sources_file.write_text(json.dumps(sources), encoding="utf-8")
    sources_file.chmod(0o600)
    try:
        script = Path(__file__).with_name("package_apply.luau")
        completed = subprocess.run([find_lune(workspace), "run", str(script), str(rbxm), prefix, str(sources_file), str(output or "")],
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
    finally:
        sources_file.unlink(missing_ok=True)
    if completed.returncode != 0:
        raise RuntimeError("Lune could not apply the package edits: " + completed.stderr.strip()[-500:])
    report = json.loads(completed.stdout.strip().splitlines()[-1])
    return {name: (report[name] if isinstance(report[name], list) else []) for name in ("changed", "ambiguous", "missing")} | {
        "matched": report["matched"]}


def publish_offline(workspace, place, selector, *, confirm=False, calls=None):
    owner = workspace.config.get("package_owner")
    if owner and place != owner:
        raise ValueError(f"Publish packages from the owner place '{owner}'")
    package = resolve(package_scripts(workspace, place), selector)
    package_id = package["package_id"]
    cache = cached_package(workspace, package_id)
    if not cache or not Path(cache["file"]).is_file():
        raise ValueError("No cached published version; open Studio and run package-refresh for this package first")
    key = read_key(workspace)
    latest = latest_version(key, package_id)
    if latest != cache["revision"]:
        raise ValueError(f"Roblox has version {latest} but the cached base is version {cache['revision']}. {ELSEWHERE} "
                         "Run package-refresh (Studio open), then package-publish again: it names what still differs")
    sources = {}
    for path in package["scripts"]:
        content = read_text(workspace.work_file(place, path))
        if content is None:
            raise ValueError(f"Local file missing: {path}; offline publishing never deletes scripts")
        sources[path] = content
    output = workspace.state / "packages" / package_id / f"draft-{secrets.token_hex(8)}.rbxm"
    try:
        report = apply_sources(workspace, cache["file"], package, sources, output if confirm is True else None)
        if report["missing"] or report["ambiguous"]:
            raise ValueError("Local files do not map onto the cached package (new, renamed or duplicate-named scripts need Studio): "
                             + ", ".join((report["missing"] + report["ambiguous"])[:5]))
        result = {"package_id": package_id, "root": package["root"], "base_revision": cache["revision"],
                  "changed": sorted(report["changed"]), "unchanged_scripts": report["matched"]}
        if not report["changed"]:
            return {**result, "state": "unchanged"}
        if confirm is not True:
            return {**result, "state": "dry_run", "next": f"package-publish --place {place} --package {package_id} --offline --confirm"}
        data = output.read_bytes()
        if latest_version(key, package_id) != cache["revision"]:
            raise ValueError("Someone published this package while the edit was being prepared; run package-refresh and retry")
        stop_if_cancelled(calls)
        revision = upload(key, package_id, data)
        cached = keep(workspace, package_id, revision, data)
        manifest = {path: digest(content) for path, content in sources.items()}
        record_publish(workspace, (package_id, revision, place, hashlib.sha256(data).hexdigest(),
                                   json.dumps(manifest, sort_keys=True), time.time()))
        return {**result, "state": "published", "revision": revision, **cached,
                "note": "Places with an unmodified copy pick this up through PackageLink auto-update when opened in Studio"}
    finally:
        output.unlink(missing_ok=True)
