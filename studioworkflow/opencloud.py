"""Roblox Open Cloud client for the MCP tools (https://create.roblox.com/docs/cloud/reference).

Every call sends the workspace's key (package_api_key_file) as x-api-key.
"""

from __future__ import annotations

from http.client import HTTPException
import json
import mimetypes
import re
import secrets
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request

from .cloud_http import stop_if_cancelled, urlopen
from .packages import read_key, tls_context

BASE = "https://apis.roblox.com"
RETRIES = 4
SECONDS = 60  # for one answer. A read that is asked again without one stays inside it
LUAU_WAIT = 45  # a client drops a call after a minute, and with it the task of code that already runs
POLL_SECONDS = 3


UNKNOWN = " The change may have been made: read it back before sending it again."


ACTIONS = {
    "key_rejected": "Check the Open Cloud key and its scopes with key-check.",
    "cloud_rate_limited": "Wait a minute, then send it once more.",
    "cloud_unreachable": "Check connectivity, then ask again.",
    "cloud_invalid_response": "Check connectivity, then ask again.",
    "cloud_http_error": "Read the status and its reason before another try.",
}


class CloudError(RuntimeError):
    def __init__(self, message, *, code="cloud_error", retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.details = {"code": code, "action": ACTIONS.get(code, "Correct the arguments.")}
        if UNKNOWN in message:
            self.details = {"code": "delivery_unknown", "action": "Read back what it changes. Do not repeat it before that."}


SCOPE_HINTS = {
    "game-passes": "game-pass:read / game-pass:write",
    "developer-products": "developer-product:read / developer-product:write",
    "luau-execution": "universe.place.luau-execution-session:write",
    "data-stores": "universe-datastores.control:list and universe-datastores.objects:*",
    "publishMessage": "universe-messaging-service:publish",
    "user-restrictions": "universe.user-restriction:read / :write",
    "legacy-badges": "legacy-universe.badge:write (create: legacy-universe.badge:manage-and-spend-robux)",
}


def _hint(url):
    for marker, scope in SCOPE_HINTS.items():
        if marker in url:
            return f" The key may be missing the scope {scope} for this experience."
    return ""


class OpenCloud:
    calls = None  # an mcp.Calls: a cancelled call sends no write

    def __init__(self, workspace, calls=None):
        self.key, self.calls = read_key(workspace), calls

    def call(self, method, path, *, query=None, body=None, form=None, files=None, content_type=None, seconds=SECONDS):
        url = BASE + path
        if query:
            url += "?" + urlencode({k: (str(v).lower() if isinstance(v, bool) else v) for k, v in query.items() if v is not None})
        headers = {"x-api-key": self.key}
        data = None
        if form is not None or files:
            data, headers["Content-Type"] = _multipart(form or {}, files or {})
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = content_type or "application/json"
        delay = 1.0
        left = seconds
        unknown = "" if method == "GET" else UNKNOWN
        for attempt in range(RETRIES + 1):
            if method != "GET":
                stop_if_cancelled(self.calls)
            request = Request(url, data=data, method=method, headers=headers)
            began = time.monotonic()
            try:
                with urlopen(request, timeout=left, context=tls_context()) as response:
                    raw = response.read()
                try:
                    return json.loads(raw) if raw.strip() else {}
                except ValueError:
                    raise CloudError(f"Open Cloud answered with something else than JSON.{unknown}",
                                     code="cloud_invalid_response", retryable=method == "GET") from None
            except HTTPError as error:
                said = self.reason(error)
                error.close()
                if error.code == 429 and attempt < RETRIES:
                    time.sleep(delay)
                    delay *= 2
                    continue
                left -= time.monotonic() - began + 1
                if error.code >= 500 and method == "GET" and attempt < 1 and left > 0:
                    time.sleep(1)
                    continue
                hint = _hint(url) if error.code in (401, 403) else ""
                code = ("key_rejected" if error.code in (401, 403) else
                        "cloud_rate_limited" if error.code == 429 else "cloud_http_error")
                raise CloudError(f"Open Cloud returned {error.code}{said}.{hint}"
                                 f"{unknown if error.code >= 500 or error.code < 400 or error.code == 408 else ''}", code=code,
                                 retryable=method == "GET" and (error.code in (408, 429) or error.code >= 500)) from None
            except (URLError, OSError, HTTPException):
                left -= time.monotonic() - began + 1
                if method == "GET" and attempt < 1 and left > 0:
                    time.sleep(1)
                    continue
                raise CloudError(f"Open Cloud is unreachable. Check connectivity.{unknown}", code="cloud_unreachable",
                                 retryable=method == "GET") from None
        raise CloudError("Open Cloud rate limited", code="cloud_rate_limited")

    def reason(self, error):
        """Why Roblox refused, from the message of its answer alone: ": why", or ""."""
        from .studio_reply import reason
        try:
            body = json.loads(error.read(65536)) if 400 <= error.code < 500 else None
        except (ValueError, OSError, HTTPException):
            return ""
        if isinstance(body, dict) and isinstance(body.get("errors"), list) and body["errors"]:
            body = body["errors"][0]
        said = body.get("message") if isinstance(body, dict) else None
        said = reason(said.replace(self.key, "[key]")).rstrip(". ") if isinstance(said, str) else ""
        return f": {said}" if said else ""

    def monetization(self, kind, universe, action, item_id=None, fields=None, image=None, page_token=None, for_sale=None):
        if kind == "game-passes":
            root, single = f"/game-passes/v1/universes/{universe}/game-passes", "gamePassId"
        else:
            root, single = f"/developer-products/v2/universes/{universe}/developer-products", "productId"
        if action == "list":
            return self.call("GET", f"{root}/creator", query={"pageSize": 50, "pageToken": page_token, "isForSale": for_sale})
        if action == "get":
            return self.call("GET", f"{root}/{_id(item_id)}/creator")
        form = {k: v for k, v in (fields or {}).items() if v is not None}
        files = {"imageFile": Path(image)} if image else {}
        if action == "create":
            if item_id:
                raise CloudError("create makes a new item and takes no id. Use update to change one. Nothing was created.")
            if not str(form.get("name") or "").strip():
                raise CloudError("name is required. Nothing was created.")
            return self.call("POST", root, form=form, files=files)
        if action == "update":
            if not form and not files:
                raise CloudError("nothing to update")
            self.call("PATCH", f"{root}/{_id(item_id)}", form=form, files=files)
            result = {"updated": True, single: item_id}
            try:
                result["current"] = self.call("GET", f"{root}/{_id(item_id)}/creator")
            except CloudError as error:  # the change was accepted: only the look at it failed
                result["current_error"] = str(error)
            return result
        raise CloudError(f"unknown action {action}")

    def run_luau(self, universe, place, script, version=None, timeout_seconds=60, wait_seconds=LUAU_WAIT):
        # Everything that can refuse comes before the POST: after it the script runs.
        deadline = time.monotonic() + (LUAU_WAIT if wait_seconds is None else float(wait_seconds))
        base = f"/cloud/v2/universes/{universe}/places/{place}" + (f"/versions/{_whole('version', version)}" if version else "")
        task = self.call("POST", f"{base}/luau-execution-session-tasks",
                         body={"script": script, "timeout": f"{max(1, min(int(timeout_seconds), 300))}s"})
        path = task.get("path")
        if not path:
            raise CloudError(f"Unexpected task response: {task}. The code may have run.{UNKNOWN}")
        while task.get("state") in (None, "QUEUED", "PROCESSING", "STATE_UNSPECIFIED"):
            left = deadline - time.monotonic()
            if left <= 0 or self.calls is not None and self.calls.gave_up():
                return {"state": task.get("state"), "task": path,
                        "note": "The script was sent and still runs. Do not run it again: call again with the task path to poll"}
            time.sleep(min(2, left))
            try:
                # A look that hangs may not take the task with it: the caller still has to get it.
                task = self.call("GET", f"/cloud/v2/{path}", seconds=min(SECONDS, max(POLL_SECONDS, left)))
            except CloudError as error:  # without the path, the only way on would be to run the code again
                return {"state": "UNKNOWN", "task": path, "error": str(error),
                        "note": "The script was sent and may have run, but its state could not be read. Do not run it again: "
                                "call again with the task path to poll"}
        result = {"state": task.get("state"), "task": path}
        if task.get("output") is not None:
            result["results"] = (task.get("output") or {}).get("results")
        if task.get("error"):
            result["error"] = task["error"]
        try:
            logs = self.call("GET", f"/cloud/v2/{path}/logs", query={"maxPageSize": 10000})
            messages = [m for entry in logs.get("luauExecutionSessionTaskLogs", []) for m in entry.get("messages", [])]
            result["logs"] = messages[-200:]
        except CloudError as error:
            result["logs_error"] = str(error)
        return result

    def poll_luau(self, task_path):
        task = self.call("GET", f"/cloud/v2/{task_path.strip('/')}")
        return {"state": task.get("state"), "results": (task.get("output") or {}).get("results"), "error": task.get("error")}

    def datastore(self, universe, action, store=None, key=None, scope=None, value=None, prefix=None,
                  page_token=None, limit=None, amount=None, allow_missing=True):
        root = f"/cloud/v2/universes/{universe}/data-stores"
        if action == "list_stores":
            filter_ = f'id.startsWith("{prefix}")' if prefix else None
            return self.call("GET", root, query={"maxPageSize": limit or 100, "pageToken": page_token, "filter": filter_})
        if not store:
            raise CloudError("store is required")
        entries = f"{root}/{_segment(store)}" + (f"/scopes/{_segment(scope)}" if scope else "") + "/entries"
        if action == "list":
            return self.call("GET", entries, query={"maxPageSize": limit or 100, "pageToken": page_token,
                                                     "filter": f'id.startsWith("{prefix}")' if prefix else None})
        if not key:
            raise CloudError("key is required")
        entry = f"{entries}/{_segment(key)}"
        if action == "get":
            return self.call("GET", entry)
        if action == "set":
            return self.call("PATCH", entry, query={"allowMissing": allow_missing}, body={"value": value})
        if action == "increment":
            return self.call("POST", f"{entry}:increment", body={"amount": 1 if amount is None else _whole("amount", amount)})
        if action == "delete":
            return self.call("DELETE", entry) or {"deleted": key}
        raise CloudError(f"unknown action {action}")

    def publish_message(self, universe, topic, message):
        if not isinstance(message, str):
            message = json.dumps(message)
        self.call("POST", f"/cloud/v2/universes/{universe}:publishMessage", body={"topic": topic, "message": message})
        return {"published": True, "topic": topic}

    def universe(self, universe):
        return self.call("GET", f"/cloud/v2/universes/{universe}")

    def place(self, universe, place):
        return self.call("GET", f"/cloud/v2/universes/{universe}/places/{place}")

    def update_place(self, universe, place, fields):
        fields = {k: v for k, v in fields.items() if v is not None}
        if not fields:
            raise CloudError("give displayName, description or serverSize")
        return self.call("PATCH", f"/cloud/v2/universes/{universe}/places/{place}",
                         query={"updateMask": ",".join(fields)}, body=fields)

    def create_badge(self, universe, name, description="", image=None, expected_cost=0, payment_source=1, enabled=True):
        if not isinstance(name, str) or not name.strip():
            raise CloudError("name is required. Nothing was created.")
        form = {"name": name, "description": "" if description is None else description, "paymentSourceType": payment_source,
                "expectedCost": 0 if expected_cost is None else _whole("expected_cost", expected_cost),
                "isActive": enabled is not False, "idempotencyKey": str(uuid.uuid4())}
        return self.call("POST", f"/legacy-badges/v1/universes/{universe}/badges", form=form,
                         files={"files": Path(image)} if image else {})

    def update_badge(self, badge_id, fields):
        fields = {k: v for k, v in fields.items() if v is not None}
        if not fields:
            raise CloudError("nothing to update")
        self.call("PATCH", f"/legacy-badges/v1/badges/{_id(badge_id)}", body=fields)
        return {"updated": True, "badge_id": badge_id}

    def restrictions(self, universe, action, user_id=None, duration_seconds=None, display_reason=None,
                     private_reason=None, exclude_alts=False, page_token=None):
        root = f"/cloud/v2/universes/{universe}/user-restrictions"
        if action == "list":
            return self.call("GET", root, query={"maxPageSize": 100, "pageToken": page_token})
        if action == "get":
            return self.call("GET", f"{root}/{_id(user_id)}")
        if action in ("ban", "unban"):
            restriction = {"active": action == "ban"}
            if action == "ban":
                restriction.update({"privateReason": private_reason or "", "displayReason": display_reason or "",
                                    "excludeAltAccounts": bool(exclude_alts)})
                if duration_seconds is not None:
                    seconds = _whole("duration_seconds", duration_seconds)
                    if seconds < 1:
                        raise CloudError("duration_seconds must be above 0. Leave it out for a ban without an end. Nothing was changed.")
                    restriction["duration"] = f"{seconds}s"
            return self.call("PATCH", f"{root}/{_id(user_id)}",
                             query={"updateMask": "gameJoinRestriction", "idempotencyKey.key": str(uuid.uuid4()),
                                    "idempotencyKey.firstSent": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                             body={"gameJoinRestriction": restriction})
        raise CloudError(f"unknown action {action}")


def _id(value):
    if value is None or not str(value).strip().isdigit():
        raise CloudError("a numeric id is required")
    return str(value).strip()


def _whole(name, value):
    if isinstance(value, bool) or not re.fullmatch(r"[+-]?[0-9]+(?:\.0+)?", str(value).strip()):
        raise CloudError(f"{name} must be a whole number. Nothing was changed.")
    return int(str(value).strip().split(".")[0])


def _segment(name):
    """A name as one step of an address. "." and ".." have no encoded form: they stand for what holds the name."""
    if str(name) in (".", ".."):
        raise CloudError(f"{name!r} cannot be named in an Open Cloud address. Nothing was sent.")
    return quote(str(name), safe="")


def _multipart(fields, files):
    boundary = "----studioworkflow" + secrets.token_hex(12)
    parts = []
    for name, value in fields.items():
        if value is None:
            continue  # it would be sent as the word None
        if isinstance(value, bool):
            value = "true" if value else "false"
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    for name, path in files.items():
        path = Path(path).expanduser()
        if not path.is_file():
            raise CloudError(f"image file not found: {path}")
        if path.stat().st_size > 5 * 1024 * 1024:
            raise CloudError("images must be at most 5 MB")
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{path.name}"\r\n'
                     f"Content-Type: {kind}\r\n\r\n".encode() + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"
