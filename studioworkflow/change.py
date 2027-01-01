"""Staged replacements. Only the local commit is transactional. Delivery and save are separate effects."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sqlite3
import stat
import tempfile

from . import bridge, edit_owner, mcp_health, observer_save, studio_lifecycle, syntax
from .config import read_config


CLOUD_VERSION_PROOF = "cloud_version_after_script_edit"
MAX_FILES = 16
MAX_BYTES = 1024 * 1024
_LITERAL = re.compile(r'(?:-?[0-9]{1,18}(?:\.[0-9]{1,18})?|true|false|"[^"\\\r\n]{0,128}"|\'[^\'\\\r\n]{0,128}\')')


def receipt_confirmed(receipt, place):
    if receipt.get("via") == observer_save.VIA:
        return observer_save.confirmed(receipt, place)
    version = receipt.get("version")
    return (receipt.get("via") == "studio-mcp" and receipt.get("state") in ("saved", "nothing_new")
            and receipt.get("proof") != CLOUD_VERSION_PROOF and receipt.get("receipt_confirmed", True) is True
            and receipt.get("read_only", False) is False
            and (receipt["state"] == "nothing_new" and version is None or type(version) is int and version > 0)
            and receipt.get("ok", True) is True and not receipt.get("error") and receipt.get("place", place) == place)


@dataclass
class Edit:
    path: str
    before: str  # in the place
    local: str  # the same code in the file, which can have other line endings
    after: str
    identity: tuple = field(repr=False)
    mode: int
    literal: bool

    @property
    def owner_identity(self):
        return self.identity[:2] + self.identity[3:]  # omit script instance


def lock_path(game, place, path):
    name = bridge.digest(place + "/" + bridge.path_collision_key(path))
    return game.state / f"change-{name}.lock"


def locked(game, place, path):
    if not isinstance(getattr(game, "state", None), Path):
        return False
    lock = lock_path(game, place, path)
    if bridge.is_link(lock):
        return True
    try:
        with lock.open("r+b") as stream:
            bridge.lock_file(stream, blocking=False)
        return False
    except FileNotFoundError:
        return False
    except OSError:
        return True


def plain(root, file):
    current = root
    for segment in file.relative_to(root).parts:
        current /= segment
        if bridge.is_link(current):
            raise ValueError("Cannot edit through a link or junction")
    info = file.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
        raise ValueError("Expected a single regular script no larger than 1 MiB")
    return stat.S_IMODE(info.st_mode)


def paths_for(edits):
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_FILES:
        raise ValueError(f"edits requires 1 to {MAX_FILES} script replacements")
    seen = set()
    for entry in edits:
        if not isinstance(entry, dict) or entry.keys() - {"path", "old", "new", "sha256"}:
            raise ValueError("Each replacement accepts path, old, new and optional sha256")
        path = bridge.safe_relative(entry.get("path"))
        key = bridge.path_collision_key(path)
        if not path.endswith(".luau") or len(path) > 512 or key in seen:
            raise ValueError("Use one replacement per distinct .luau file")
        seen.add(key)
        old, new = entry.get("old"), entry.get("new")
        if not isinstance(old, str) or not old or not isinstance(new, str) or old == new or "\0" in new:
            raise ValueError("Each replacement needs nonempty old and a different text new")
        if len(old) + len(new) > MAX_BYTES:
            raise ValueError("Replacement too large")
        yield path


def source(ws, db, place, path):
    session = ws.require_ready(db, place)
    generation = edit_owner.generation(session)
    if not generation:
        raise edit_owner.refusal(None, code="inventory_incomplete")
    if ws.outbound_pause(db, place)["paused"]:
        raise ValueError("Outbound delivery is paused")
    if ws.waits_for_save(place):
        raise ValueError(f"{observer_save.EDITS_WAIT} {observer_save.SETTLE}")
    record = db.execute("""SELECT s.source,s.metadata,b.source AS base,i.session,i.instance_id
        FROM scripts s JOIN file_bases b USING(place,path) JOIN file_identities i USING(place,path)
        WHERE s.place=? AND s.path=?""", (place, path)).fetchone()
    if not record or record["base"] != record["source"]:
        raise ValueError(f"Missing or changed baseline for {path}. Check changes and history.")
    meta = json.loads(record["metadata"])
    if "~" in path and (not bridge._script_guid(path, meta) or not bridge._supports_guids(session)):
        raise ValueError(f"Cannot verify duplicate script identity for {path}")
    if (meta.get("ambiguous") or not record["instance_id"] or record["instance_id"] != meta.get("instance_id")
            or session["session"] != record["session"] or ws.package_delivery_block(place, meta)):
        raise ValueError(f"Unverified script identity or package delivery blocked for {path}")
    if path in ws._pending_operations(db, place, (path,)) or db.execute("""
            SELECT 1 FROM leases WHERE place=?1 AND path=?2
            UNION ALL SELECT 1 FROM autosync WHERE place=?1 AND path=?2 AND state='blocked' LIMIT 1""",
                  (place, path)).fetchone():
        raise ValueError(f"Script held, blocked or pending. Check history for {path}.")
    return record["source"], (session["session"], session["epoch"], record["instance_id"],
                              session["snapshot_id"], session["last_snapshot"], generation)


def require_owner(ws, db, place, expected=None):
    owner = edit_owner.read(ws, place, db=db)
    if not owner.ready or owner.read_only or (expected is not None and owner.identity != expected):
        raise edit_owner.refusal(owner)


def prepare(ws, place, entries):
    edits = []
    total = 0
    with ws.connect() as db:
        db.execute("BEGIN")
        require_owner(ws, db, place)
        for entry in entries:
            path, old, new = entry["path"], entry["old"], entry["new"]
            target = ws.work_file(place, path)
            mode = plain(ws.root, target)
            if not ws._spelled(place, path) or not mode & stat.S_IWUSR:
                raise ValueError(f"Check the exact spelling and write permission of {path}")
            before, identity = source(ws, db, place, path)
            local = bridge.read_text(target)
            if (local is None or not bridge.same_code(before, local)
                    or "sha256" in entry and entry["sha256"] not in (bridge.digest(before), bridge.digest(local))):
                raise ValueError(f"Local file or expected hash changed for {path}. Read it again.")
            if before != local:  # the place's own line endings go back to it
                old, new = (bridge.with_endings_of(text, before) for text in (old, new))
            if before.find(old) < 0 or before.find(old) != before.rfind(old):
                raise ValueError(f"old must match exactly once in {path}")
            after = before.replace(old, new, 1)
            total += len(after.encode("utf-8"))
            if total > MAX_BYTES:
                raise ValueError("Updated scripts together exceed 1 MiB")
            literal = bool(path.endswith("Config.luau") and _LITERAL.fullmatch(old) and _LITERAL.fullmatch(new)
                           and re.search(r"(?m)^\s*[A-Za-z_]\w*\s*=\s*" + re.escape(old) + r"\s*[,;]?\s*$", before))
            edits.append(Edit(path, before, local, after, identity, mode, literal))
    return edits


def check(ws, place, edits):
    with tempfile.TemporaryDirectory(prefix="change-", dir=ws.state) as temp:
        for edit in edits:
            target = Path(temp, "studio", place, "Files", edit.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(edit.after, encoding="utf-8", newline="")
        return syntax.check_syntax(temp, place, [e.path for e in edits], limit=8)


def verify(ws, db, place, edits, *, changed):
    require_owner(ws, db, place, edits[0].owner_identity)
    if read_config(ws.root) != ws.config:
        raise ValueError("Workspace configuration changed during change")
    for edit in edits:
        file = ws.work_file(place, edit.path)
        in_file, in_place = (edit.after, edit.after) if changed else (edit.local, edit.before)
        if (plain(ws.root, file) != edit.mode or bridge.read_text(file) != in_file
                or source(ws, db, place, edit.path) != (in_place, edit.identity)):
            raise ValueError(f"File, source or session changed for {edit.path}. Inspect history.")


def restore(ws, place, written):
    result = {}
    for edit in reversed(written):
        try:
            file = ws.work_file(place, edit.path)
            if plain(ws.root, file) != edit.mode:
                raise ValueError("File permissions changed")
            if bridge.read_text(file) != edit.local:
                bridge.atomic_write(file, edit.local, edit.mode, previous=edit.after)
            result[edit.path] = "restored"
        except (ValueError, OSError):
            result[edit.path] = "preserved_conflict"
    return result


@contextlib.contextmanager
def writer(ws):
    with contextlib.closing(sqlite3.connect(ws.database.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        ws._begin(db)
        yield db


@contextlib.contextmanager
def held(ws, db, place, edits, report, *, reverting=False):
    """Holds every file of a batch in a transaction of its own and frees them with the last file, so a process that
    dies between two files leaves a batch that the bridge does not send."""
    if len(edits) < 2:
        yield
        return
    holds = []

    def free():
        return db.executemany("DELETE FROM leases WHERE place=? AND path=? AND created=?", holds).rowcount

    if not reverting:
        verify(ws, db, place, edits, changed=False)
    for edit in edits:
        ws._hold(db, place, edit.path)
        holds.append((place, edit.path, ws._held_since(db, place, edit.path)))
    db.commit()
    try:
        ws._begin(db)
        if free() != len(holds):
            raise ValueError("A file hold changed before the batch could proceed.")
        yield
    except Exception:
        db.rollback()
        if report["delivery"] == "unknown":
            # A partial batch could leave on the next autosync scan.
            report["held"] = [edit.path for edit in edits]
            raise
        ws._begin(db)
        free()
        db.commit()
        raise


def commit(ws, place, edits, report, cancelled):
    # The bridge takes the same SQLite writer lock before enqueueing any automatic delivery.
    written = []
    with writer(ws) as db, held(ws, db, place, edits, report):
        verify(ws, db, place, edits, changed=False)
        try:
            for edit in edits:
                if cancelled():
                    raise ValueError("Change cancelled")
                ws.archive(db, edit.local)
                ws.archive(db, edit.after)
                ws.event(db, place, edit.path, "local_saved", {"hash": bridge.digest(edit.after)})
                target = ws.work_file(place, edit.path)
                plain(ws.root, target)
                try:
                    bridge.atomic_write(target, edit.after, edit.mode, previous=edit.local)
                except OSError:
                    report["write_unconfirmed"] = edit.path
                    report["delivery"] = "unknown"
                    raise
                written.append(edit)
            db.commit()
        except Exception:
            report["rollback"] = restore(ws, place, written)
            if "preserved_conflict" in report["rollback"].values():
                report["delivery"] = "unknown"
            raise


def rollback_unsent(ws, place, edits, report):
    # Once delivery could have happened, a rewrite could enqueue a second remote mutation.
    def unsent(db):
        require_owner(ws, db, place, edits[0].owner_identity)
        if read_config(ws.root) != ws.config:
            return False
        for edit in edits:
            if source(ws, db, place, edit.path) != (edit.before, edit.identity):
                return False
            if db.execute("""SELECT 1 FROM operations WHERE place=? AND path=? AND source=?
                           AND session=? AND epoch=? LIMIT 1""",
                          (place, edit.path, edit.after, *edit.identity[:2])).fetchone():
                return False
        return True

    with writer(ws) as db:
        if not unsent(db):
            return None
        with held(ws, db, place, edits, report, reverting=True):
            # Taking durable holds released the writer lock. Check again before touching the first file.
            if len(edits) > 1 and not unsent(db):
                db.commit()
                return None
            result = restore(ws, place, edits)
            partial = len(edits) > 1 and "preserved_conflict" in result.values()
            for edit in edits:
                if partial:
                    ws._hold(db, place, edit.path)
                if result[edit.path] == "restored":
                    ws.event(db, place, edit.path, "local_saved", {"hash": bridge.digest(edit.local)})
            db.commit()
            return result


def run(game, args, *, wait, save, proof, cancelled):
    if args.keys() - {"place", "edits", "check", "sync", "save", "confirm", "publish", "timeout"}:
        raise ValueError("Unsupported change option")
    place = game.place(args.get("place"))
    paths = list(paths_for(args.get("edits")))
    for field in ("sync", "save", "confirm", "publish"):
        if field in args and type(args[field]) is not bool:
            raise ValueError(f"{field} must be a boolean")
    sync, saving = args.get("sync", True), args.get("save", False)
    if args.get("publish") or saving and (not sync or args.get("confirm") is not True):
        raise ValueError("change never publishes. A separately approved save requires sync=true and confirm=true.")
    if args.get("check", "syntax") != "syntax":
        raise ValueError("change supports check=syntax only")
    timeout = args.get("timeout", 30)
    if type(timeout) not in (int, float) or not 0 <= timeout <= 120:
        raise ValueError("timeout must be between 0 and 120 seconds")
    if sync != game.config["auto_sync"]:
        raise ValueError("sync must match workspace auto_sync. Local writes may otherwise be delivered unexpectedly.")
    if bridge.is_link(game.state) or bridge.is_link(game.state / "index.sqlite3"):
        raise ValueError("Linked workspace state is unsafe for change")
    report = {"ok": False, "place": place, "phase": "guard", "files": paths, "delivery": "not_started",
              "save": "not_requested" if not saving else "not_started", "play_test": "not_run"}
    with contextlib.ExitStack() as stack:
        ws = stack.enter_context(contextlib.closing(bridge.Workspace(game.root, read_only=True)))
        if ws.config != game.config:
            raise ValueError("Workspace configuration changed. Restart the connector.")
        for path in sorted(paths):
            lock = lock_path(game, place, path)
            if bridge.is_link(lock) or lock.exists() and (not lock.is_file() or lock.stat().st_nlink != 1):
                raise ValueError("Linked change lock")
            stream = stack.enter_context(lock.open("a+b"))
            try:
                with edit_owner.PROBE:
                    bridge.lock_file(stream, blocking=False)
            except BlockingIOError:
                raise ValueError(f"Another change owns {path}. Wait for it to finish.") from None
        edits = prepare(ws, place, args["edits"])
        report["phase"] = "syntax"
        report["syntax"] = check(ws, place, edits)
        checked = report["syntax"].get("checked")
        if report["syntax"].get("ok") is not True or type(checked) is not int or checked != len(edits):
            return {**report, **mcp_health.issue("Syntax check failed or incomplete", "syntax", code="syntax_failed"),
                    "action": "Fix the replacement and run change again."}
        if all(e.literal for e in edits):
            report["play_test"] = "not needed: config-only"
        owner = edits[0].owner_identity

        def check_batch():
            with ws.connect() as db:
                db.execute("BEGIN")
                verify(ws, db, place, edits, changed=True)
            # The read transaction may have held an older snapshot during the file reads.
            require_owner(ws, None, place, owner)

        if saving:
            with edit_owner.PROBE:
                operation = stack.enter_context(studio_lifecycle.operation(game, place, "change"))
            operation.change_session = owner[:2]
            operation.edit_generation = owner[-1]
            operation.check_batch = check_batch
        try:
            report["phase"] = "edit"
            commit(ws, place, edits, report, cancelled)
            report["delivery"] = "pending" if sync else "local_only"
            if sync:
                report["phase"] = "sync"
                if cancelled():
                    raise ValueError("Change cancelled")
                require_owner(ws, None, place, owner)
                response = wait(game, {"place": place, "paths": paths, "timeout": timeout})
                synced = response.get("all_synced") is True
                if synced:
                    check_batch()
                else:
                    require_owner(ws, None, place, owner)
                report["sync"] = [{k: row[k] for k in ("path", "state", "operation") if k in row}
                                  for row in response.get("files", [])]
                if not synced:
                    raise ValueError("Sync not confirmed. Inspect wait_synced and history.")
                report["delivery"] = "observed"
            if saving:
                report["phase"] = "save"
                if cancelled():
                    raise ValueError("Change cancelled")
                require_owner(ws, None, place, owner)
                report["save"] = "unconfirmed"
                team = operation.change_session[0].startswith("tc")
                if team:
                    report.update(save_via=observer_save.VIA, retryable=False, receipt_confirmed=False,
                                  instance_edits_verified=False)
                receipt = save(game, {"place": place, "action": "save"})
                state = receipt.get("state")
                via = receipt.get("via")
                if state in ("saved", "nothing_new", "unconfirmed"):
                    try:
                        require_owner(ws, None, place, owner)
                    except ValueError as lost:
                        if team or via == "studio-mcp":
                            operation.finish({"state": "unconfirmed", "via": observer_save.VIA if team else via,
                                              "code": "save_unconfirmed"})
                        return {**report, **mcp_health.issue(lost, "save", code="save_unconfirmed"),
                                "receipt_confirmed": False, "retryable": False,
                                "action": "Do not resend or close. Inspect saved content."}
                report.update(save=state or "unconfirmed", receipt_confirmed=False, instance_edits_verified=False)
                if via:
                    report["save_via"] = via
                if team or via == observer_save.VIA:
                    report["retryable"] = False
                    if not team or not observer_save.confirmed(receipt, place):
                        state = state if via == observer_save.VIA and state in ("failed", "blocked") else "unconfirmed"
                        issue = mcp_health.issue("Team Create save not confirmed. The observed edits remain in place.",
                                                 "save", code=receipt.get("code") or "save_unconfirmed")
                        return {**report, **issue, "save": state, "save_via": observer_save.VIA,
                                **observer_save.sync_fields(receipt),
                                "action": receipt.get("action") or "Do not resend or close. Inspect saved content."}
                    report["receipt_confirmed"] = True
                if (state not in ("saved", "nothing_new", "unconfirmed") or receipt.get("error")
                        or receipt.get("ok", True) is not True or receipt.get("place", place) != place):
                    if state in ("saved", "nothing_new"):
                        report["save"] = "failed"
                    issue = mcp_health.issue("Save refused or not confirmed. The observed edits remain in place.",
                                             "save", code=receipt.get("code") or "save_failed")
                    issue["action"] = receipt.get("action") or "Inspect Studio and saved content before any retry."
                    return {**report, **issue}
                version = receipt.get("version") if state in ("saved", "nothing_new") else None
                if receipt.get("proof") == CLOUD_VERSION_PROOF:
                    report["proof"] = CLOUD_VERSION_PROOF
                    if version is None:
                        version = receipt.get("observed_version")
                if version is not None:
                    if type(version) is not int or version < 1:
                        raise ValueError("Invalid saved version. Inspect Studio before retrying.")
                    report["save_version"] = version
                if not team:
                    report["receipt_confirmed"] = receipt_confirmed(receipt, place)
                    if not report["receipt_confirmed"]:
                        report["save"] = "not_asked" if via == "autosave" else "unconfirmed"
                report["phase"] = "proof"
                if team:
                    report["saved_content"] = None
                if cancelled():
                    raise ValueError("Change cancelled")
                require_owner(ws, None, place, owner)
                query = {"paths": paths}
                if version is not None:
                    query["version"] = version
                evidence = proof(game, place, query)
                expected = {edit.path: bridge.digest(edit.after) for edit in edits}
                saved = {row["path"]: row.get("saved_sha") for row in evidence.get("scripts", [])}
                check_batch()
                if team:
                    rows = evidence.get("scripts", [])
                    if (evidence.get("read_only") is not True or evidence.get("place") != place
                            or type(evidence.get("version")) is not int or evidence["version"] != version
                            or len(rows) != len(expected) or saved.keys() != expected.keys()
                            or any(type(row.get("version")) is not int or row["version"] != version
                                   or row.get("expected_sha") != expected[row["path"]] for row in rows)):
                        raise ValueError("Cannot verify the requested scripts in the receipt version.")
                    if any(row.get("contained") is False and row.get("saved_sha") and
                           row["saved_sha"] != row["expected_sha"] for row in rows):
                        report["saved_content"] = False
                    if any(row.get("contained") is not True for row in rows):
                        raise ValueError("Saved scripts differ or could not be verified in the receipt version.")
                if (evidence.get("ok") is not True or type(evidence.get("version")) is not int
                        or evidence["version"] < 1 or version is not None and evidence["version"] != version
                        or len(evidence.get("scripts", [])) != len(edits) or saved != expected):
                    raise ValueError("Saved content not confirmed. Inspect studio action=saved with paths.")
                report["version"] = evidence["version"]
                report["saved_content"] = True
                report["content_proof"] = "sha256"
            return {**report, "phase": "done", "ok": True}
        except Exception as error:
            if report["delivery"] == "pending":
                report["delivery"] = "unknown"
                with contextlib.suppress(Exception):
                    rollback = rollback_unsent(ws, place, edits, report)
                    if rollback:
                        report["rollback"] = rollback
                        if set(rollback.values()) == {"restored"}:
                            report["delivery"] = "no_dispatch_observed"
                        elif len(edits) > 1:
                            report["held"] = paths
            if report.get("save_via") == observer_save.VIA:
                if report["phase"] == "save":
                    return {**report, **mcp_health.issue("Team Create save not confirmed.", "save",
                                                        code="save_unconfirmed"),
                            "save": "unconfirmed", "action": "Do not resend or close. Inspect saved content."}
                return {**report, **mcp_health.issue("Content verification incomplete.", report["phase"],
                                                    code="saved_content_unverified"),
                        "action": "Inspect studio action=saved with paths and the receipt version. Do not resend."}
            return {**report, **mcp_health.issue(error, report["phase"], code="change_failed"),
                    "action": ("The batch stays on hold. Review changes and history before releasing any file. "
                               "Do not repeat the batch." if report.get("held") else
                               "Inspect changes, history and saved content. Do not repeat writes or close Studio.")}
