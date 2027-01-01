"""Apply one pinned local source to independent configured Studio places."""

from __future__ import annotations

import math

from . import edit_owner
from .bridge import digest, read_text, safe_relative
from .progress import Progress
from .studio import open_place, studio_pids


def apply_to_places(workspace, places, path, *, wait=20, ready_timeout=120, force=False, progress=None):
    """The first place is the source. Every target still goes through queue_apply's per-place
    conflict checks and compare-and-swap, and no target file is copied before confirmation."""
    places = [name.strip() for name in places.split(",")] if isinstance(places, str) else list(places)
    if not places or any(not name for name in places):
        raise ValueError("--places needs comma-separated place aliases")
    if len(set(places)) != len(places):
        raise ValueError("--places must not repeat a place alias")
    unknown = [name for name in places if name not in workspace.config["places"]]
    if unknown:
        raise ValueError("Unknown place alias: " + ", ".join(unknown))
    if not math.isfinite(wait) or wait < 0 or not math.isfinite(ready_timeout) or ready_timeout < 0:
        raise ValueError("Apply and readiness timeouts must be finite and nonnegative")
    path = safe_relative(path)
    source_place = places[0]
    with workspace.lock, workspace.connect() as connection:
        # Pin the targets' hashes before any launch or wait, so a reconnect cannot
        # swap a newer target for a cached edit.
        connection.execute("BEGIN")
        placeholders = ",".join("?" for _ in places)
        initial = {row["place"]: row for row in connection.execute(f"""
            SELECT s.place, s.hash, c.session, json_extract(s.metadata,'$.instance_id') AS instance_id
            FROM scripts s LEFT JOIN sessions c USING(place)
            WHERE s.path=? AND s.place IN ({placeholders})""", [path, *places])}
        if source_place not in initial:
            raise ValueError("Source script not found in the observed inventory")
        source = read_text(workspace.work_file(source_place, path))
        if source is None:
            raise ValueError("Source local file is missing; no implicit Studio deletion")
    requested_hash = digest(source)
    results = []
    source_confirmed = False
    with Progress("apply", source_place, progress) as report:
        for index, place in enumerate(places):
            if index and not source_confirmed:
                results.append({"place": place, "path": path, "state": "skipped",
                                "reason": "The source place did not confirm the pinned source"})
                continue
            opened = False
            operation = None
            report.update("preparing_place", target_place=place, completed_places=index, total_places=len(places))
            try:
                status = workspace.status(place, compact=True)[place]
                # An offline observer may belong to a Studio that is still loading; a second
                # copy of the same place would end one of the sessions.
                if status["state"] == "offline" and not studio_pids(workspace.config["places"][place]["place_id"]):
                    report.update("opening_place", target_place=place)
                    open_place(workspace, place, progress=progress)
                    opened = True
                report.update("waiting_for_ready", target_place=place, timeout_seconds=ready_timeout)
                workspace.wait_ready(place, ready_timeout, progress=progress)
                owner = edit_owner.read(workspace, place)
                if not owner.ready or owner.read_only:
                    raise edit_owner.refusal(owner)
                options = {"source": source, "force": force, "expected_owner": owner}
                if place in initial and (index == 0 or not force):
                    previous = initial[place]
                    options["expected_studio_hash"] = previous["hash"]
                    options["expected_instance"] = previous["session"], previous["instance_id"]
                if index == 0:
                    # The opening snapshot may refresh a stale clean local file; that old
                    # copy must not become a batch overwrite.
                    options["expected_hash"] = requested_hash
                report.update("applying", target_place=place, requested_sha256=requested_hash)
                result = workspace.queue_apply(place, path, **options)
                operation = result.get("id")
                if operation:
                    report.update("waiting_for_confirmation", target_place=place, operation_id=operation,
                                  timeout_seconds=wait)
                    result = workspace.wait_operation(operation, wait)
                confirmed = (result["state"] in ("applied", "unchanged")
                             and result.get("confirmed_sha256") == requested_hash
                             and (result["state"] == "unchanged" or
                                  (result.get("observed") == 1 and result.get("source_matches_requested") is True)))
                if confirmed and edit_owner.read(workspace, place) != owner:
                    raise edit_owner.refusal(code="edit_owner_changed")
                result = {**result, "place": place, "path": path, "opened": opened, "ok": confirmed}
                if result["state"] == "applied" and not result.get("observed"):
                    result.update(confirmed=False, retryable=False,
                                  hint=f"Read operation {operation} for the source observation. Do not repeat apply.")
                elif result["state"] in ("applied", "unchanged") and not confirmed:
                    result = {**result, "state": "failed", "operation_state": result["state"],
                              "error": "Studio did not confirm the requested source hash"}
                if index == 0:
                    source_confirmed = confirmed
            except Exception as error:
                result = {"place": place, "path": path, "state": "failed", "opened": opened,
                          "ok": False, "error": str(error), "type": type(error).__name__}
                if operation:
                    result.update(id=operation, state="uncertain", confirmed=False, retryable=False,
                                  hint=f"Read operation {operation} and the current inventory. Do not repeat apply.")
                if getattr(error, "details", None):
                    result["details"] = error.details
            results.append(result)
            report.update("place_finished", target_place=place, state=result["state"],
                          completed_places=index + 1, total_places=len(places))
    successes = sum(bool(result.get("ok")) for result in results)
    ok = successes == len(places)
    state = "unchanged" if ok and all(result["state"] == "unchanged" for result in results) else (
        "applied" if ok else "partial" if successes else "failed")
    return {"state": state, "ok": ok, "source_place": source_place, "path": path,
            "requested_sha256": requested_hash, "results": results,
            "note": "Studio sessions stay open for reuse; this command does not save or publish places"}
