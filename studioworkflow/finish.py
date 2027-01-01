"""One call from the last saved file to a verdict: syntax, delivery, the same text on both sides and, only when asked,
one save whose version is compared by hash. It reads and saves through the tools that already do each part."""

import copy
import os
from pathlib import Path
import sqlite3
import subprocess
import time

from . import edit_owner, mcp_jobs, observer_save
from .change import receipt_confirmed

LISTED = 20
SPENT_SHOWN = 100  # milliseconds in all, below which nobody asks where they went
SAVE_MARGIN = 5  # seconds that keep the verdict of a sync that did not end inside the call that asked for a save
SAVED_PATHS, SAVED_NAMES = 32, 256  # files that one read of a saved version compares, and names in all their paths
IN_PLACE = ("in_sync", "applied")
NOT_SENT = ("held", "blocked", "package")  # what the bridge says of a pending edit that waits for a decision
EARLIER = "previous_save_unconfirmed"  # the code of a save that an older one without an answer holds back
AGAIN = "The sync goes on by itself. Call finish again with the same paths."
NEXT = {
    "pending": AGAIN,
    "play": "The place is in Play: report the edit as pending, keep Play running and call finish after it.",
    "busy": "The local index was busy and nothing was read. Call finish again.",
    "offline": "status says what is connected and what to call. Do not report the files as delivered.",
    "not_in_place": "Settle each file by its state and detail, then call finish again. Do not report them as delivered.",
}
STILL_ARRIVING = "The list of scripts of the place is still arriving, so nothing is proven yet. Call finish again in a few seconds."
ON_ITS_WAY = "The bridge has not closed an earlier edit, which can still reach the place. Call finish again."
CHANGED = "A file changed while it was being checked. Call finish again."
NEVER_AGAIN = "Do not save again. "
SETTLE = NEVER_AGAIN + "studio action=resolve_save settles it: it reads the saved versions and saves nothing."
SYNC_SETTLES = 3  # seconds. The bridge closes its own row of a file a moment after the place has the text
COMPARE = NEVER_AGAIN + "studio action=saved with these paths shows whether a saved version holds them."
NEVER_LEFT = ("The files are in the place and nothing was saved: this save stopped before anything was sent, and note says why. "
              "Settle that, then ask for the same save again.")
STAND_IN = ("This call saved nothing: Studio has no save tool, and Team Create saves by itself every few minutes. "
            "studio action=saved with paths shows later whether a version holds them.")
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
    own._studio = None  # past the limit of a call, other calls use or close the connection of `game`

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
    spent = {}
    owner = edit_owner.read(game, place) if saving and isinstance(game, core.Game) else None
    report = in_place(core, game, place, paths, began + max(0.0, seconds), a.get("offline_wait") or 0, spent)
    delivered, checked = report.pop("delivered", paths), report.pop("checked_files", None)

    def edited():
        """Whether a file has another text now than the one that was compiled and seen in the place."""
        return bool(checked) and checked[1] != stamps(core, *checked[0], checked[2])

    def check_batch():
        if edited():
            raise observer_save._Blocked("sync_pending", reason="mirror_changed")

    def bind(operation):
        operation.change_session = owner.identity[:2]
        operation.edit_generation = owner.identity[4]
        operation.check_batch = check_batch

    if saving and report["ok"] and "syntax" in report:
        report = {**report, "ok": False, "save": "not_asked",
                  "next": "The place holds these files, but nothing compiled them, so nothing was saved: syntax_note says why."}
    elif saving:
        if report["ok"] and owner is not None:
            current = edit_owner.read(game, place)
            if not current.ready or current.read_only or owner.ready and owner != current:
                report.update(ok=False, verdict="pending", next="The Edit session changed. Call finish again.")
            else:
                owner = current
                game = copy.copy(game)
                game._finish_save = bind  # this request alone, including its last check just before dispatch
        report = save(core, game, a, place, delivered, report, edited) if report["ok"] else {**report, "save": "not_asked"}
        if report["ok"] and edited():
            first = f"{SETTLE} " if report["next"].startswith(SETTLE) else NEVER_AGAIN
            report.update(ok=False, verdict="saved_newer_text", next=first + "A file changed during the save, so this "
                          "version can hold a text that nobody compiled. Call finish again with the same paths, without save.")
    return {**report, "seconds": round(time.monotonic() - began, 1),
            **({"spent_ms": spent} if sum(spent.values()) >= SPENT_SHOWN else {})}


def phase(name):
    if progress := mcp_jobs.callback():
        progress({"phase": name})


def stamps(core, files, paths):
    """What tells an edit made during the check. None for paths is every script file of the place."""
    if paths is None:
        found = (Path(folder, name) for folder, _, names in os.walk(files) for name in names if name.endswith(".luau"))
        return {file: core.file_stamp(file) for file in found}
    return {path: core.file_stamp(core.place_file(files, path)) for path in paths}


def in_place(core, game, place, paths, deadline, offline_wait, spent):
    """Whether these files compile and the place holds their text. Without paths, the whole place. `spent` takes the
    milliseconds of each part of the wait, as the bridge and the comparison tell them."""
    def add(answer):
        for name, passed in (answer.get("spent_ms") or {}).items():
            spent[name] = spent.get(name, 0) + passed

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
    unchecked = {} if syntax.get("ok") is True else {"syntax": "not_checked", "syntax_note": syntax.get("error")}
    if paths:
        phase("waiting_for_sync")
        answer = waited(core, game, place, paths, deadline, offline_wait)
        add(answer)
        rows = answer.get("files") or []
        # A write can be confirmed while a newer text of the same file still waits.
        left = [row if row["state"] not in IN_PLACE else {**row, "state": "pending"} for row in rows
                if row["state"] not in IN_PLACE or row.get("local_matches_place", row["state"] == "in_sync") is not True]
        if left:
            return {**base, **unchecked, **undelivered(left, len(rows), answer)}
        if (len(rows) != len(paths) or {row["path"] for row in rows} != set(paths)
                or answer.get("all_synced", True) is not True or not whole and len(present) != len(paths)):
            return {**base, **unchecked, "verdict": "pending",
                    "next": "The wait did not confirm every requested file. Call finish again."}
    if whole:
        phase("comparing_place")
        status = quiet(core, game, place)  # before the comparison: a write that lands after it would go unseen
        compared = game.cli("verify", "--place", place, "--limit", LISTED)
        add(compared)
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
    return core.tool_wait_synced(game, {"place": place, "paths": paths, "offline_wait": offline_wait,
                                        "timeout": max(0.0, deadline - time.monotonic())}, rows_only=True)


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
    unseen = (answer.get("inventory") or {}).get("state", "current") not in ("current", "updating")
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
    kinds = "differing", "pending_writes", "local_only", "missing_local"
    counts = {f"{name}_count": compared[f"{name}_count"] for name in kinds if compared.get(f"{name}_count")}
    lists = {name: compared[name] for name in kinds if compared.get(name)}
    arriving = "updating" in (compared.get("inventory") or {})
    observed = compared.get("state") == "ready" and (compared.get("inventory") or {}).get("state") == "current"
    # The bridge closes these by itself, except a write whose result is unknown.
    closing = set(lists) == {"pending_writes"} and all(row.get("state") != "uncertain" for row in lists["pending_writes"])
    kind = "play" if playing or compared.get("state") == "play" else (
        "pending" if arriving or compared.get("state") == "refreshing" else "offline" if not observed else
        "pending" if closing else "not_in_place")
    # What matched the last text seen says nothing of a place that nobody observes now.
    return {"verdict": "pending" if kind == "play" else kind, **({"in_place": compared.get("matching")} if observed else {}),
            **counts, **lists, "next": STILL_ARRIVING if kind == "pending" and arriving else
            ON_ITS_WAY if kind == "pending" and closing else NEXT[kind]}


def settled(core, game, place, edited):
    """A save asked before the bridge closed its rows, or the editor its round of changes, would be refused as
    sync_pending. The save itself still checks.
    A newer text of these files is not waited for: nothing compiled it."""
    until = time.monotonic() + SYNC_SETTLES
    while time.monotonic() < until and not core.CALLS.gave_up():
        try:
            row = ((game.bridge_health() or {}).get("status") or {}).get(place) or {}
        except (core.ToolError, *SKIPPED):
            return
        busy = "updating" in row or type(row.get("sync_pending")) is int and row["sync_pending"]
        if not busy or edited():
            return
        time.sleep(0.1)


def never_left(core, game, place, since):
    """Whether the record of this call proves that its save sent nothing. A save leaves the phase starting, on the disk,
    before its first request to anyone. An error that its own record does not explain proves nothing."""
    record = core.studio_lifecycle.status(game, place)
    return ((record.get("operation"), record.get("phase"), record.get("owner_pid")) == ("save", "starting", os.getpid())
            and record["started_at"] >= since and not record["active"] and not record.get("unconfirmed_receipt"))


def save(core, game, a, place, paths, report, edited):
    """One request, whatever it answers. After it only the saved version is read."""
    phase("settling")
    settled(core, game, place, edited)
    if edited():
        return {**report, "ok": False, "verdict": "pending", "save": "not_asked", "next": CHANGED}
    if core.CALLS.gave_up():
        return {**report, "ok": False, "verdict": "not_saved", "save": "not_asked", "next": "The call was cancelled before the save."}
    phase("saving")
    wanted = {"place": place, "action": "save", **({"notes": a["notes"]} if a.get("notes") else {})}
    unknown, since = {**report, "ok": False, "verdict": "save_unknown", "save": "unknown", "next": COMPARE}, time.time()
    try:
        receipt = core.tool_studio(game, wanted)
    except core.studio_lifecycle.Busy as error:
        earlier = bool(error.status.get("unconfirmed_receipt"))
        return {**report, "ok": False, "verdict": "save_unknown" if earlier else "not_saved", "save": "not_asked",
                "note": str(error), "next": held_back(core, error.status) if earlier else
                "The files are in the place and nothing was saved: another Studio operation holds this place. status "
                "mode=health shows it. Ask for the save again after it ends."}
    except (core.ToolError, *SKIPPED) as error:
        if never_left(core, game, place, since):
            return {**report, "ok": False, "verdict": "not_saved", "save": "not_asked", "note": str(error), "next": NEVER_LEFT}
        return {**unknown, "note": str(error)}
    if not isinstance(receipt, dict) or not isinstance(receipt.get("state"), str):
        return {**unknown, "note": "The save gave no answer that says what it did."}
    state, confirmed = receipt["state"], receipt_confirmed(receipt, place)
    stand_in = receipt.get("via") == "autosave" and state == "saved"  # the read of a version in place of a save
    version = next((receipt[key] for key in ("version", "observed_version")
                    if type(receipt.get(key)) is int and receipt[key] > 0), None)
    said = "not_asked" if stand_in else "unconfirmed" if state in ("saved", "nothing_new") and not confirmed else state
    report = {**report, "save": said, "receipt_confirmed": confirmed, "instance_edits_verified": False,
              **observer_save.sync_fields(receipt),
              **{key: receipt[key] for key in ("code", "error", "message", "held", "pending", "instance_edits_from_this_server")
                 if receipt.get(key)}}
    if receipt.get("code") == EARLIER:
        return {**report, "ok": False, "verdict": "save_unknown", "save": "not_asked", "next": SETTLE}
    if state not in ("saved", "nothing_new", "unconfirmed"):
        if state not in ("failed", "blocked", "busy", "not_open", "needs_user_action", "waiting_for_autosave",
                          "unverified", "not_saved"):
            return {**unknown, "note": "The save returned an unknown state.",
                    "next": SETTLE if receipt.get("via") in (observer_save.VIA, observer_save.STUDIO) else COMPARE}
        return {**report, "ok": False, "verdict": "not_saved",
                "next": next((receipt[key] for key in ("next", "action", "note", "message") if receipt.get(key)),
                             "status says what to do.")}
    if paths:
        phase("checking_saved_content")
        report = {**report, **saved_content(core, game, place, paths, version, confirmed)}
    else:
        report = {**report, "ok": confirmed, "verdict": "saved" if confirmed else "save_unknown",
                  **({"version": version} if version else {}), "saved_content": "not_compared",
                  "next": ("" if confirmed else NEVER_AGAIN) + "studio action=saved with paths compares files with the saved version."}
    if stand_in:
        report.update(next="This call saved nothing. This version holds the files. No instance edit is proven."
                      if report["ok"] else STAND_IN, verdict="content_saved" if report["ok"] else "not_saved")
    elif not confirmed and receipt.get("via") in (observer_save.VIA, observer_save.STUDIO):  # blocked until it is settled
        report["next"] = f"{SETTLE} {report['next'].removeprefix(NEVER_AGAIN)}"
    return report


def held_back(core, status):
    """What tells the outcome of the save that holds this one back."""
    if status.get("active") and status.get("phase") in ("saving", "confirming_saved_version"):
        return f"{NEVER_AGAIN}Another call is saving this place now. After it, {COMPARE.removeprefix(NEVER_AGAIN)}"
    return SETTLE


def reads(paths):
    """The paths in the groups that one read of a saved version takes."""
    group, names = [], 0
    for path in paths:
        size = path.count("/") + 1
        if group and (len(group) == SAVED_PATHS or names + size > SAVED_NAMES):
            yield group
            group, names = [], 0
        group.append(path)
        names += size
    if group:
        yield group


def comparable(path):
    """Whether a saved version can be asked for this file. One name that it refuses would refuse the whole read."""
    from .saved_content import _target
    try:
        return bool(_target(Path(path)))
    except ValueError:
        return False


def saved_content(core, game, place, paths, version, confirmed):
    rows = [{"path": path, "contained": None, "reason": "name_not_comparable"} for path in paths if not comparable(path)]
    odd = {row["path"] for row in rows}
    try:
        for group in reads([path for path in paths if path not in odd]):
            query = {"paths": group, **({"version": version} if version else {})}
            answer = core.saved_proof(game, place, query)
            version = answer["version"]
            compared = answer["scripts"]
            if ([row.get("path") for row in compared] != group
                    or answer.get("ok") is not True and all(row.get("contained") is True for row in compared)):
                raise ValueError("The saved comparison did not confirm the requested list of files.")
            rows += compared
    except (core.ToolError, KeyError, *SKIPPED) as error:
        return {"ok": False, "verdict": "saved_not_compared" if confirmed else "save_unknown", "saved_content": "not_compared",
                **({"version": version} if version else {}), "note": str(error)[:300],
                "next": NEVER_AGAIN + "note says why the comparison did not end. studio action=saved with these paths compares them later."}
    missing = [{key: row[key] for key in ("path", "contained", "reason") if key in row}
               for row in rows if row.get("contained") is not True]
    if missing or len(rows) != len(paths):
        differs = any(row.get("contained") is False for row in missing)  # None is a file that could not be compared
        return {"ok": False, "verdict": ("saved_differs" if differs else "saved_not_compared") if confirmed else "save_unknown",
                **({"version": version} if version else {}), "saved_content": "differs" if differs else "not_compared",
                "not_proven": len(missing), "files": missing[:LISTED],
                **({"file_count": len(missing)} if len(missing) > LISTED else {}),
                "next": NEVER_AGAIN + "This version is not shown to hold these files: check changes, then studio action=saved."}
    proof = {"ok": True, "version": version, "saved_content": "sha256", "saved_files": len(rows)}
    if not confirmed:
        return {**proof, "verdict": "content_saved",
                "next": NEVER_AGAIN + "This version holds the files. Who saved it and any instance edit are not proven."}
    return {**proof, "verdict": "saved",
            "next": "Nothing else to call: this saved version holds the files that were compared. It was not published."}
