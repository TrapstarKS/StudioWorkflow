"""One call from the last saved file to a verdict: syntax, delivery, the same text on both sides and, only when asked,
one save whose version is compared by hash. It reads and saves through the tools that already do each part."""

import copy
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from . import mcp_jobs, observer_save
from .change import CLOUD_VERSION_PROOF
from .mcp_bridge import WAIT_PATHS

LISTED = 20
SAVE_MARGIN = 5  # seconds that keep the verdict of a sync that did not end inside the call that asked for a save
SAVED_PATHS = 32  # files that one read of a saved version compares
IN_PLACE = ("in_sync", "applied")
NOT_SENT = ("held", "blocked", "package")  # what the bridge says of a pending edit that waits for a decision
EARLIER = "previous_save_unconfirmed"  # the code of a save that an older one without an answer holds back
AGAIN = "The sync goes on by itself. Call finish again with the same paths."
NEXT = {
    "pending": AGAIN,
    "play": "The place is in Play: report the edit as pending, keep Play running and call finish after it.",
    "busy": "The local index was busy and nothing was read. Call finish again.",
    "offline": "status says what is connected and what to call. Do not report the files as delivered.",
    "not_in_place": "Settle each file by its state, then call finish again. Do not report them as delivered.",
}
ON_ITS_WAY = "The bridge has not closed an earlier edit, which can still reach the place. Call finish again."
CHANGED = "A file changed while it was being checked. Call finish again."
NEVER_AGAIN = "Do not save again. "
SETTLE = NEVER_AGAIN + "studio action=resolve_save settles it: it reads the saved versions and saves nothing."
SYNC_SETTLES = 3  # seconds. The bridge closes its own row of a file a moment after the place has the text
COMPARE = NEVER_AGAIN + "studio action=saved with these paths shows whether a saved version holds them."
SKIPPED = OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError


def run(core, game, a):
    saving = core.flag(a, "save")
    if saving:
        core.require_confirm(a, "save=true saves the place to Roblox. Nothing was done.")
    if "notes" in a and (not saving or not isinstance(a["notes"], str)):
        raise core.ToolError("notes must be text and only goes with save=true. Nothing was done.")
    many = a.get("paths")
    if many is not None and not isinstance(many, list):
        raise core.ToolError("paths must be a list of file paths")
    place, paths = core.mcp_reads.scripts(game, a, ([a["path"]] if a.get("path") else []) + (many or []))
    paths = list(dict.fromkeys(paths))
    call = core.CALLS.current()
    if not saving or call is None:
        return finish(core, game, a, place, paths, saving)
    own = copy.copy(game)

    def task():
        with core.CALLS.lent(call):
            return finish(core, own, a, place, paths, saving)
    # A save must not be cut in the middle: past the limit of a call it goes on, and its handle tells how it ended.
    return mcp_jobs.answer(game.root, place, "finish", task, core.CALL_SECONDS, core.CALLS)


def finish(core, game, a, place, paths, saving):
    began = time.monotonic()
    seconds = core.CALL_SECONDS if a.get("timeout") is None else float(a["timeout"])
    if core.CALLS.current() is not None:
        seconds = min(seconds, core.CALL_SECONDS - (SAVE_MARGIN if saving else 0))
    report = in_place(core, game, place, paths, began + max(0.0, seconds), a.get("offline_wait") or 0)
    delivered, checked = report.pop("delivered", paths), report.pop("checked_files", None)
    if saving and report["ok"] and "syntax" in report:
        report = {**report, "ok": False, "save": "not_asked",
                  "next": "The place holds these files, but nothing compiled them, so nothing was saved: syntax_note says why."}
    elif saving:
        report = save(core, game, a, place, delivered, report) if report["ok"] else {**report, "save": "not_asked"}
        if report["ok"] and checked and checked[1] != stamps(core, *checked[0], checked[2]):
            report.update(ok=False, verdict="saved_newer_text", next=NEVER_AGAIN + "A file changed during the save, so this "
                          "version can hold a text that nobody compiled. Call finish again with the same paths, without save.")
    return {**report, "seconds": round(time.monotonic() - began, 1)}


def phase(name):
    if progress := mcp_jobs.callback():
        progress({"phase": name})


def stamps(core, files, paths):
    """What tells an edit made during the check. None for paths is every script file of the place."""
    if paths is None:
        found = (Path(folder, name) for folder, _, names in os.walk(files) for name in names if name.endswith(".luau"))
        return {file: core.file_stamp(file) for file in found}
    return {path: core.file_stamp(core.place_file(files, path)) for path in paths}


def in_place(core, game, place, paths, deadline, offline_wait):
    """Whether these files compile and the place holds their text. Without paths, the whole place."""
    phase("checking_files")
    base, whole = {"ok": False, "place": place}, not paths
    if whole:
        reply = game.cli("changes", "--place", place)
        listed = core.differing_files(reply)
        if listed is None:
            raise core.ToolError(core.UNDATED_NOTE)
        # A blocked file is asked about by name: its text can equal the place's while the answer to a write is unknown.
        blocked = ((reply.get("status") or {}).get(place) or {}).get("sync_issues") or []
        paths = sorted({*listed, *(issue["path"] for issue in blocked if issue.get("path"))})
    files, watched = core.place_files(game, place), None if whole else paths
    before = stamps(core, files, watched)
    present = [] if whole else [path for path in paths if before[path]]
    syntax = compiled(core, game, place, present) if whole or present else {}
    if syntax.get("ok") is False:
        return {**base, "verdict": "syntax_error", "errors": syntax.get("errors"),
                **({"error_count": syntax["error_count"]} if syntax.get("truncated") else {}),
                "next": "Fix these lines and call finish again. A saved file is sent as it is, so the place can already "
                        "hold this text."}
    unchecked = {} if syntax.get("ok") else {"syntax": "not_checked", "syntax_note": syntax.get("error")} if syntax else {}
    if paths:
        phase("waiting_for_sync")
        answer = waited(core, game, place, paths, deadline, offline_wait)
        rows = answer["files"]
        # A write can be confirmed while a newer text of the same file still waits.
        left = [row if row["state"] not in IN_PLACE else {**row, "state": "pending"} for row in rows
                if row["state"] not in IN_PLACE or row.get("local_matches_place") is False]
        if left:
            return {**base, **unchecked, **undelivered(left, len(rows), answer)}
    if whole:
        phase("comparing_place")
        status = quiet(core, game, place)  # before the comparison: a write that lands after it would go unseen
        compared = game.cli("verify", "--place", place, "--limit", LISTED)
    if before != stamps(core, files, watched):
        return {**base, "verdict": "pending", "next": CHANGED}
    if whole:
        if compared.get("in_sync") is not True or (compared.get("inventory") or {}).get("state") != "current":
            return {**base, **unchecked, **different(compared, core.mcp_bridge.in_play(status))}
        if status.get("sync_pending"):  # every text is equal now, but a write that already left can still land
            return {**base, **unchecked, "verdict": "pending", "next": ON_ITS_WAY}
    return {"ok": True, "verdict": "in_place", "place": place, "checked": compared["matching"] if whole else len(paths),
            **unchecked, "delivered": paths, "checked_files": ((files,), before, watched),
            "next": ("The place holds these files, but nothing compiled them: syntax_note says why." if unchecked else
                     "Nothing else to check: the place holds these files. No saved version was compared.")}


def waited(core, game, place, paths, deadline, offline_wait):
    """wait_synced in lists that the bridge answers itself: a longer one is read file by file from the index."""
    answers = [core.tool_wait_synced(game, {"place": place, "paths": paths[start:start + WAIT_PATHS],
                                            "offline_wait": offline_wait if not start else 0,
                                            "timeout": max(0.0, deadline - time.monotonic())})
               for start in range(0, len(paths), WAIT_PATHS)]
    if len(answers) == 1:
        return answers[0]
    seen = [answer["inventory"] for answer in answers if answer.get("inventory")]
    return {"files": [row for answer in answers for row in answer["files"]],
            "inventory": next((one for one in seen if one.get("state") != "current"), None),
            "note": " | ".join(dict.fromkeys(answer["note"] for answer in answers if answer.get("note"))) or None}


def quiet(core, game, place):
    """The status of the place once no write is on its way, or as it is after the time the bridge takes to close its rows."""
    until = time.monotonic() + SYNC_SETTLES
    while True:
        status = game.cli("status", "--place", place).get(place) or {}
        if not status.get("sync_pending") or status.get("state") != "ready" or time.monotonic() >= until or core.CALLS.gave_up():
            return status
        time.sleep(0.1)


def compiled(core, game, place, paths):
    try:
        return game.cli("syntax", "--place", place, "--limit", LISTED, *(part for path in paths for part in ("--path", path)))
    except (core.ToolError, *SKIPPED) as error:  # without the compiler the delivery still has an answer
        return {"ok": None, "error": str(error)[:300]}


def undelivered(rows, total, answer):
    unseen = (answer.get("inventory") or {}).get("state", "current") != "current"
    # Only the first ones are listed, and one that needs a decision must not hide behind those on their way.
    rows = sorted(rows, key=lambda row: row["state"] == "pending" and row.get("sync") not in NOT_SENT)
    states = {row["state"] for row in rows}
    playing = any(row.get("blocked_by") == "play" for row in rows)
    waiting = states <= {"pending"} and not any(row.get("sync") in NOT_SENT for row in rows)
    kind = ("play" if playing else "pending" if waiting else "busy" if "busy" in states else
            "offline" if unseen or states & {"offline", "waiting_for_editor", "unknown"} else "not_in_place")
    kept = [{key: row[key] for key in ("path", "state", "sync", "detail", "operation", "result", "next") if row.get(key)}
            for row in rows[:LISTED]]
    note = answer.get("note")
    if note is None:
        note = " | ".join(sorted({row["note"] for row in rows if row.get("note")})) or None
    return {"verdict": "pending" if kind in ("play", "busy") else kind, "in_place": total - len(rows), "not_in_place": len(rows),
            "files": kept, **({"note": note} if note else {}),
            "next": next((row["next"] for row in kept if "next" in row), NEXT[kind])}


def different(compared, playing):
    counts = {key: compared[key] for key in ("differing_count", "local_only_count", "missing_local_count") if compared.get(key)}
    lists = {key: compared[key] for key in ("differing", "local_only", "missing_local") if compared.get(key)}
    observed = compared.get("state") == "ready" and (compared.get("inventory") or {}).get("state") == "current"
    kind = "play" if playing or compared.get("state") == "play" else (
        "pending" if compared.get("state") == "refreshing" else "not_in_place" if observed else "offline")
    # What matched the last text seen says nothing of a place that nobody observes now.
    return {"verdict": "pending" if kind == "play" else kind, **({"in_place": compared.get("matching")} if observed else {}),
            **counts, **lists, "next": NEXT[kind]}


def receipt_confirmed(receipt, place):
    if receipt.get("via") == observer_save.VIA:
        return observer_save.confirmed(receipt, place)
    return (receipt.get("via") == "studio-mcp" and receipt.get("state") in ("saved", "nothing_new")
            and receipt.get("proof") != CLOUD_VERSION_PROOF and receipt.get("receipt_confirmed", True) is True
            and (receipt["state"] == "nothing_new" or type(receipt.get("version")) is int)
            and receipt.get("ok", True) is True and not receipt.get("error") and receipt.get("place", place) == place)


def settled(core, game, place):
    """A save asked before the bridge closed its rows would be refused as sync_pending. The save itself still checks."""
    until = time.monotonic() + SYNC_SETTLES
    while time.monotonic() < until and not core.CALLS.gave_up():
        try:
            row = ((game.bridge_health() or {}).get("status") or {}).get(place) or {}
        except (core.ToolError, *SKIPPED):
            return
        if type(row.get("sync_pending")) is not int or not row["sync_pending"]:
            return
        time.sleep(0.1)


def save(core, game, a, place, paths, report):
    """One request, whatever it answers. After it only the saved version is read."""
    if core.CALLS.gave_up():
        return {**report, "ok": False, "verdict": "not_saved", "save": "not_asked", "next": "The call was cancelled before the save."}
    phase("settling")
    settled(core, game, place)
    phase("saving")
    wanted = {"place": place, "action": "save", **({"notes": a["notes"]} if a.get("notes") else {})}
    try:
        receipt = core.tool_studio(game, wanted)
        if not isinstance(receipt, dict) or not isinstance(receipt.get("state"), str):
            raise ValueError("The save gave no answer that says what it did.")
    except core.studio_lifecycle.Busy as error:
        earlier = bool(error.status.get("unconfirmed_receipt"))
        return {**report, "ok": False, "verdict": "save_unknown" if earlier else "not_saved", "save": "not_asked",
                "note": str(error), "next": SETTLE if earlier else
                "The files are in the place and nothing was saved: another Studio operation holds this place."}
    except (core.ToolError, *SKIPPED) as error:
        return {**report, "ok": False, "verdict": "save_unknown", "save": "unknown", "note": str(error),
                "next": COMPARE}
    state, confirmed = receipt["state"], receipt_confirmed(receipt, place)
    version = next((receipt[key] for key in ("version", "observed_version") if type(receipt.get(key)) is int), None)
    report = {**report, "save": state, "receipt_confirmed": confirmed, "instance_edits_verified": False,
              **{key: receipt[key] for key in ("code", "error", "instance_edits_from_this_server") if receipt.get(key)}}
    if receipt.get("code") == EARLIER:
        return {**report, "ok": False, "verdict": "save_unknown", "save": "not_asked", "next": SETTLE}
    if state not in ("saved", "nothing_new", "unconfirmed"):
        return {**report, "ok": False, "verdict": "not_saved",
                "next": receipt.get("next") or receipt.get("action") or receipt.get("note") or "status says what to do."}
    if not paths:
        return {**report, "ok": confirmed, "verdict": "saved" if confirmed else "save_unknown",
                **({"version": version} if version else {}), "saved_content": "not_compared",
                "next": ("" if confirmed else NEVER_AGAIN) + "studio action=saved with paths compares files with the saved version."}
    phase("checking_saved_content")
    report = {**report, **saved_content(core, game, place, paths, version, confirmed)}
    if not confirmed and receipt.get("via") == observer_save.VIA:  # its block stays until the versions settle it
        report["next"] = f"{SETTLE} {report['next'].removeprefix(NEVER_AGAIN)}"
    return report


def saved_content(core, game, place, paths, version, confirmed):
    rows = []
    try:
        for start in range(0, len(paths), SAVED_PATHS):
            query = {"paths": paths[start:start + SAVED_PATHS], **({"version": version} if version else {})}
            answer = core.saved_proof(game, place, query)
            version = answer["version"]
            rows += answer["scripts"]
    except (core.ToolError, KeyError, *SKIPPED) as error:
        return {"ok": False, "verdict": "saved_not_compared" if confirmed else "save_unknown", "saved_content": "not_compared",
                **({"version": version} if version else {}), "note": str(error)[:300],
                "next": NEVER_AGAIN + "studio action=saved with these paths compares them once Open Cloud can be read."}
    missing = [{key: row[key] for key in ("path", "contained", "reason") if key in row}
               for row in rows if row.get("contained") is not True]
    if missing or len(rows) != len(paths):
        return {"ok": False, "verdict": "saved_differs" if confirmed else "save_unknown", "version": version,
                "saved_content": "differs", "files": missing[:LISTED],
                **({"file_count": len(missing)} if len(missing) > LISTED else {}),
                "next": NEVER_AGAIN + "This version is not shown to hold these files: check changes, then studio action=saved."}
    proof = {"ok": True, "version": version, "saved_content": "sha256", "saved_files": len(rows)}
    if not confirmed:
        return {**proof, "verdict": "content_saved",
                "next": NEVER_AGAIN + "This version holds the files. Who saved it and any instance edit are not proven."}
    return {**proof, "verdict": "saved",
            "next": "Nothing else to call: this saved version holds the files that were compared. It was not published."}
