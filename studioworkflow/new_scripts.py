"""Creates in the place the scripts that are only files under Files/ yet. Each one leaves once, through the create
operation of the editor that has the place, and is confirmed only when the bridge saw the place hold its text."""

from __future__ import annotations

import collections
import contextlib
from dataclasses import dataclass, field
import json
from pathlib import PurePosixPath
import re
import sqlite3
import time
import urllib.error

from . import bridge, capabilities, edit_owner, mcp_route, observer_save, saved_content


MAX_PATHS = 100
WAIT_SECONDS = 45  # the whole call: clients give up after about a minute
CONFIRM_SECONDS = 10  # kept at the end of it to see the scripts in the place
SETTLE_SECONDS = 3  # another text seen for this long in the place is the text it has
DOUBT_SECONDS = 60  # no editor takes a request later than this, so what it shows after that is the answer
READY_SECONDS = 10  # for an editor between two inventories or busy with the bridge
# What the plugin and the observer watch. A script created anywhere else would never become a file.
ROOTS = ("Workspace", "ReplicatedFirst", "ReplicatedStorage", "ServerScriptService", "ServerStorage", "StarterPlayer",
         "StarterGui", "StarterPack", "Lighting", "SoundService")
CLOSED = ("No editor has this place open. connect joins without Studio, and studio action=open opens it. Ask before "
          "either.")
PAUSED = "Outbound delivery is paused. pause_sync paused=false resumes it."
HELD = "A checkout holds this file. hold action=release frees it."
LOST = ("It left for the editor and no valid answer came back, and the place was not seen holding it. Look for it with "
        "get_instance before anything else. It is never sent again by itself.")
UNSEEN = ("The editor answered that it made it, but the place was not seen holding this file yet. Call wait_synced "
          "with this path. Do not create it again.")
SHOWN = ("The place was seen holding this text, but the bridge could not confirm it yet: {}. Call wait_synced with "
         "this path. Do not create it again.")
PART = ("The editor made it, but says that a part of it did not reach Team Create, so nothing else left. Read its "
        "warnings, look for it with get_instance and do not create it again.")
CHANGED = "The file changed again after this text left. wait_synced says what it needs."
ENDINGS = "The place keeps this text with other line endings, and the file now holds the same."
NEWER = "The text changed again after this one left. The file and the place hold the same newer text."
NOTE = ("confirmed means that the editor was seen holding the text of the file. Team Create acknowledges no new "
        "instance, so whether a saved version holds it is another question (studio action=saved). Call wait_synced "
        "with every file you saved: the ones that require a new script waited for it.")


class Stop(Exception):
    """Nothing else leaves in this call."""


class Lost(Stop):
    """The last edit left and nobody knows what became of it."""


@dataclass
class NewScript:
    path: str
    names: tuple
    kind: str
    context: str | None
    source: str
    inside: list = field(default_factory=list)  # files of this call that this script is under
    requires: list = field(default_factory=list)

    @property
    def instance(self):
        return ".".join(self.names)

    @property
    def stem(self):
        return self.path.partition(".")[0]  # no segment before the ending has a dot

    @property
    def sha256(self):
        return bridge.digest(self.source)


# --- what the files ask for ---

def read_file(ws, place, path):
    path = bridge.safe_relative(path)
    names, (kind, context) = saved_content._target(PurePosixPath(path))
    if len(names) < 2 or names[0] not in ROOTS:
        raise ValueError(f"A script file goes inside one of these services: {', '.join(ROOTS)}")
    if any(re.search(r"~[0-9]+$", name) for name in names):
        raise ValueError("The editors read a name that ends in ~ and a number as one of several siblings")
    source = bridge.read_text(ws.work_file(place, path))
    if source is None:
        raise ValueError("There is no file at this path under Files/")
    if not ws._spelled(place, path):
        raise ValueError("Files/ spells this path another way, and Studio tells upper from lower case")
    if len(source) > saved_content.MAX_SOURCE_CHARS:
        raise ValueError(f"The file has more than {saved_content.MAX_SOURCE_CHARS} characters")
    return NewScript(path, names, kind, saved_content.CONTEXTS[context] if context else None, source)


def folders(path):
    parts = path.split("/")[:-1]
    return ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]


def refused(path, reason):
    return {"path": path, "state": "refused", "reason": str(reason)}


def check_pending(path, pending):
    if path in pending:
        raise ValueError(f"An earlier edit of this script is unsettled. Check history operation=\"{pending[path]['id']}\".")


def existing(ws, db, place, path):
    try:
        local = bridge.read_text(ws.work_file(place, path))
    except (OSError, UnicodeError, ValueError):
        local = None
    observed = db.execute("SELECT source FROM scripts WHERE place=? AND path=?", (place, path)).fetchone()["source"]
    same = bridge.same_code(local, observed)
    return {"path": path, "state": "already_exists", "same_source": same, **({} if same else {
        "reason": "The place has this script with another text. wait_synced sends the file or says what holds it."})}


def packaged(ws, db, place):
    """[(folder of a package, why its scripts are not edited here)]"""
    if not ws.config.get("package_owner") and ws.config.get("package_mode") != "offline":
        return []
    found = {}
    for row in db.execute("SELECT metadata FROM scripts WHERE place=? AND instr(metadata,'\"package\"')", (place,)):
        metadata = json.loads(row["metadata"])
        blocked = ws.package_delivery_block(place, metadata)
        if blocked:
            found[f"{metadata['package'].get('root')}/"] = blocked
    return list(found.items())


def plan(ws, place, paths):
    """({path: NewScript}, {path: answer about a file that is not sent})"""
    scripts, rows = {}, {}
    with ws.path_batch(), ws.connect() as db:
        db.execute("BEGIN")
        ws.require_ready(db, place)
        if ws.outbound_pause(db, place)["paused"]:
            raise ValueError(f"{PAUSED} {mcp_route.NOT_SENT}")
        if ws.waits_for_save(place):
            raise ValueError(f"{observer_save.EDITS_WAIT} {observer_save.SETTLE} {mcp_route.NOT_SENT}")
        listed = dict(db.execute("SELECT path,hash FROM scripts WHERE place=?", (place,)).fetchall())
        spelled = {bridge.path_collision_key(path): path for path in listed}
        inside = {folder for path in listed for folder in folders(path)}
        spelled_folders = {bridge.path_collision_key(folder): folder for folder in inside}
        held = {row["path"] for row in db.execute("SELECT path FROM leases WHERE place=?", (place,))}
        packages = packaged(ws, db, place)
        pending = ws._pending_operations(db, place, paths)
        for path in paths:
            try:
                check_pending(path, pending)
                if path in listed:
                    rows[path] = existing(ws, db, place, path)
                    continue
                script = read_file(ws, place, path)
                if path in held:
                    raise ValueError(HELD)
                other = spelled.get(bridge.path_collision_key(path)) or next(
                    (spelled_folders[key] for folder in folders(path) if folder not in inside
                     and (key := bridge.path_collision_key(folder)) in spelled_folders), None)
                if other:
                    raise ValueError(f"The place spells it {other}, and a disk can take both names for one file")
                for root, blocked in packages:
                    if path.startswith(root):
                        raise ValueError(blocked)
            except (ValueError, OSError) as error:  # a text that is not UTF-8 is a ValueError
                rows[path] = refused(path, error)
            else:
                scripts[path] = script

        same = collections.defaultdict(list)
        for script in scripts.values():
            same[bridge.path_collision_key(script.stem)].append(script.path)
        for named in same.values():
            for path in named if len(named) > 1 else ():
                rows[path] = refused(path, f"These files give one name to several scripts: {', '.join(named)}")
                del scripts[path]

        stems = {script.stem: path for path, script in scripts.items()}
        for path, script in scripts.items():
            script.inside = [stems[folder] for folder in folders(path) if folder in stems]
            if not ws.config.get("sync_hold_dependents", True):
                continue
            for target in ws._requires(place, path, script.source):
                if target.startswith(script.stem + "/") or target == path:
                    continue  # its own child can only come after it
                if target in scripts or target in rows:
                    script.requires.append(target)
                elif target not in listed and (why := ws._pending_module(db, place, target)):
                    rows[path] = refused(path, f"It requires {target}, which {why}. Pass both in one call")
    return {path: script for path, script in scripts.items() if path not in rows}, rows


def ordered(scripts):
    """A script before the ones under it, and a module before the scripts that require it, except where they require
    each other."""
    left = {script.path: script for script in sorted(scripts, key=lambda script: (len(script.names), script.path))}
    while left:
        free = [script for script in left.values() if not left.keys() & set(script.inside)]
        first = next((script for script in free if not left.keys() & set(script.requires)), free[0])
        yield left.pop(first.path)


# --- the editor ---

def outcome(error, host):
    """What an error proves about an edit: "not_started", "refused", "unsent" or, without any proof, "unknown"."""
    text, cause = str(error), error.__cause__
    if (getattr(error, "details", None) or {}).get("code") == mcp_route.UNKNOWN_DETAILS["code"]:
        return "unknown"
    if isinstance(cause, urllib.error.HTTPError):
        if mcp_route.queue_refusal(error) or mcp_route.never_started(error):
            return "not_started"
        return "refused" if cause.code in (400, 401) else "unknown"
    if text.endswith("Nothing was changed."):
        return "refused"
    said = mcp_route.NOT_SENT, "No edit sent", "Request not queued"
    if isinstance(error, host.NotLive) or any(words in text for words in said):
        return "unsent"
    return "unsent" if cause is not None and host.never_sent(cause) else "unknown"


def absent(error, names):
    """An editor reported exactly this missing child. It might instead have lost a parent."""
    prefix = f'{".".join(names[:-1]) or "game"} has no child named '
    raw = prefix + f'"{names[-1]}"'
    for answer in (error, error.__cause__):
        if isinstance(answer, mcp_route.Answered):
            return str(answer) == raw
    # Rust quotes the name using Debug, Studio interpolates it as is.
    return mcp_route.observer_refusal(error, 400) in (raw, prefix + json.dumps(names[-1], ensure_ascii=False))


def partial(answer):
    return isinstance(answer.get("delivery"), dict) and answer["delivery"].get("status") == "partial"


class Batch:
    def __init__(self, host, game, ws, place, seconds):
        self.host, self.game, self.ws, self.place = host, game, ws, place
        self.deadline = time.monotonic() + seconds
        self.last_send = self.deadline - min(CONFIRM_SECONDS, seconds / 2)
        self.view = None
        self.view = self.ready()
        self.backend, = capabilities.plan(self.view, "create").require(host.ToolError)
        self.writer = mcp_route.one_session(host, game)
        self.writer.expected, self.writer.call = self.view.session, None
        self.known = set()  # instances that this editor showed or made
        self.folders = []
        self.sent = {}
        self.lost = None
        self.details = {}

    def ready(self):
        """Waits for a complete inventory from the editor this call began with."""
        until = min(self.deadline, time.monotonic() + READY_SECONDS)
        delays = self.host.backoff(0.5)
        while True:
            view = edit_owner.read(self.game, self.place)
            if view.ready and not view.read_only:
                if self.view and (self.view.session != view.session or self.view.instances != view.instances
                                  or self.view.instances and self.view != view):
                    raise Stop("The place changed editors during this call. Call again with the same paths.")
                return view
            if view.ready:
                raise Stop("This Team Create observer is read-only.")
            if self.host.CALLS.gave_up():
                raise Stop("The call was cancelled.")
            if view.state not in ("refreshing", "recovering", "unverified") or time.monotonic() >= until:
                raise Stop(f"{mcp_route.IN_PLAY}." if view.state == "play" else
                           CLOSED if view.vacant or view.state == "offline" else str(edit_owner.refusal(view)))
            self.host.pause(delays, until)

    def ask(self, request):
        """The editor's answer. The request goes again only after an answer that nothing was started."""
        until = min(self.deadline, time.monotonic() + READY_SECONDS)
        delays = self.host.backoff(0.5)
        while True:
            self.ready()
            try:
                return request()
            except self.host.ToolError as error:
                if (outcome(error, self.host) != "not_started" or time.monotonic() >= until
                        or self.host.CALLS.gave_up()):
                    raise
            self.host.pause(delays, until)

    def look(self, names):
        """The instance as this editor has it now, or None. No saved copy answers here."""
        fields = {"path": list(names), "properties": []}

        def request():
            if self.backend == mcp_route.OBSERVER:
                return self.game.live(self.place, "get", **fields)
            if self.backend == mcp_route.PLUGIN:
                return mcp_route.read(self.host, self.game, self.place, "get", fields, backend=self.backend,
                                      expected_view=self.view)
            turn = mcp_route.studio_turn(self.game)
            if not turn.acquire(timeout=mcp_route.STUDIO_TURN_SECONDS):
                raise self.host.ToolError("Another call is using this Studio")
            try:
                code = mcp_route.studio_code("get", fields, self.game.place_id(self.place))
                return mcp_route.studio_answer(mcp_route.ask_studio(
                    self.host, self.game, self.place, code, settle=mcp_route.settle_seconds(self.view), edit_only=True))
            finally:
                turn.release()

        try:
            return self.ask(request)
        except (self.host.ToolError, mcp_route.Answered, RuntimeError, ValueError, OSError) as error:
            if absent(error, names):
                return None
            raise Stop(f"{'.'.join(names)} could not be read in the place: {mcp_route.short(error)}.") from error

    def create(self, names, kind, **fields):
        """The editor's answer. ValueError: it refused and nothing was made."""
        fields = {"parent": list(names[:-1]), "name": names[-1], "class": kind, **fields}
        tried = []

        def request():
            # The observer can take a request in the instant its queue gives up on it.
            if tried and self.look(names) is not None:
                raise Lost("The editor said that it started nothing, and the place has it now.")
            tried.append(names)
            if self.backend == mcp_route.OBSERVER:
                return self.host.live_write(self.writer, self.place, "create", **fields)
            return mcp_route.write(self.host, self.writer, self.place, "create", fields, backend=self.backend,
                                   expected_view=self.view if self.backend == mcp_route.PLUGIN else None)

        try:
            answer = self.ask(request)
        except self.host.ToolError as error:
            proof = outcome(error, self.host)
            if proof == "refused":
                raise ValueError(f"The editor refused it: {mcp_route.short(error)}") from error
            raise (Lost if proof == "unknown" else Stop)(f"{mcp_route.short(error)}.") from error
        except (ValueError, OSError, RuntimeError, sqlite3.Error, KeyError, TypeError) as error:
            if tried:
                raise Lost("The editor gave no usable result for the create.") from error
            raise
        delivery = answer.get("delivery") if isinstance(answer, dict) else None
        if not isinstance(answer, dict) or isinstance(delivery, dict) and delivery.get("status") == "session_ended":
            raise Lost("The editor's session ended during the edit.")
        self.known.add(tuple(names))
        return answer

    def parents(self, script):
        for depth in range(1, len(script.names)):
            names = script.names[:depth]
            if names in self.known:
                continue
            found, called = self.look(names), ".".join(names)
            if found is not None:
                if found.get("path") != called:
                    raise ValueError(f"The place has more than one {called}, so nothing says which one it goes in")
                self.known.add(names)
                continue
            if depth == 1:
                raise ValueError(f"The place has no {called}")
            stem = "/".join(script.path.split("/")[:depth])
            for ending in saved_content.KINDS:
                if self.ws.work_file(self.place, f"{stem}.{ending}").is_file():
                    raise ValueError(f"It goes inside {stem}.{ending}, which the place does not have. Pass both in "
                                     "one call")
            with self.ws.connect() as db:
                self.ws._begin(db)
                self.gate(db)
                self.reserve(db, stem)
            self.folders.append({"path": called, "state": "unknown"})
            try:
                answer = self.create(names, "Folder")
            except Lost as error:
                raise Stop(f"No valid answer came back about the new folder {called}. Look for it with get_instance "
                           f"before calling again. {error}") from error
            except (Stop, ValueError):
                self.folders.pop()
                self.settle(stem, "create_refused")
                raise
            self.folders[-1]["state"] = "created"
            self.settle(stem, "create_made")
            if partial(answer):
                self.folders[-1].update(delivery="partial", warnings=answer.get("warnings") or [])
                raise Stop(f"{called}: {PART}")
            if answer.get("path", called) != called:
                raise ValueError(f"Another {called} appeared meanwhile, so nothing says which one it goes in. Rename "
                                 "or delete one of them")

    def reserve(self, db, path, **details):
        """Records that this create is about to leave. Refused while another one, of any process, has no known end."""
        # A folder, a module and a script with a RunContext can all name the same child.
        stem = path.partition(".")[0]
        siblings = [stem, *(f"{stem}.{ending}" for ending in saved_content.KINDS)]
        pending = self.ws._pending_operations(db, self.place, siblings)
        for sibling in siblings:
            check_pending(sibling, pending)
            if db.execute("SELECT 1 FROM scripts WHERE place=? AND path=?", (self.place, sibling)).fetchone():
                raise ValueError(f"The place got {sibling} during the call")
            last = db.execute("""SELECT kind,at FROM events WHERE place=? AND path=?
                AND kind IN ('create_sent','create_refused','create_made','added') ORDER BY id DESC LIMIT 1""",
                              (self.place, sibling)).fetchone()
            if last and last["kind"] == "create_sent" and time.time() - last["at"] < DOUBT_SECONDS:
                raise ValueError(f"A create of {sibling} left less than {DOUBT_SECONDS} seconds ago and its end is not known. "
                                 "Look for it with get_instance before calling again")
        self.ws.event(db, self.place, path, "create_sent", details)

    def settle(self, path, kind):
        with contextlib.suppress(sqlite3.OperationalError), self.ws.connect() as db:
            self.ws.event(db, self.place, path, kind, {})

    def gate(self, db):
        """For a folder too, in one transaction with the record that it is about to leave."""
        session = self.ws.require_ready(db, self.place)
        if ((session["session"], session["epoch"]) != self.view.identity[:2]
                or self.view.instances and edit_owner.generation(session) != self.view.identity[4]):
            raise Stop("The place changed editors during this call. Call again with the same paths.")
        if self.ws.outbound_pause(db, self.place)["paused"]:
            raise Stop(PAUSED)
        if self.ws.waits_for_save(self.place):
            raise Stop(f"{observer_save.EDITS_WAIT} {observer_save.SETTLE}")

    def allow(self, script):
        """The last look at the index and the file before this script leaves."""
        with self.ws.connect() as db:
            self.ws._begin(db)
            self.gate(db)
            key = self.place, script.path
            if db.execute("SELECT 1 FROM leases WHERE place=? AND path=?", key).fetchone():
                raise ValueError(HELD)
            if bridge.read_text(self.ws.work_file(*key)) != script.source:
                raise ValueError("The file changed during the call. Call again when it is complete")
            self.ws.archive(db, script.source)
            self.reserve(db, script.path, hash=script.sha256)

    def send(self, script):
        """Raises ValueError when this script is refused and Stop when nothing else may leave."""
        if self.host.CALLS.gave_up():
            raise Stop("The call was cancelled.")
        if time.monotonic() >= self.last_send:
            raise Stop("The time of this call ended. Call again with the same paths: what is there stays as it is.")
        self.parents(script)
        found = self.look(script.names)
        if found is not None:
            raise ValueError(f"The place already has a {found.get('class')} named {script.instance}. A second one with "
                             "that name was not created")
        self.allow(script)
        properties = {"RunContext": script.context} if script.context else None
        self.sent[script.path], self.lost = script, script.path  # lost until the editor says otherwise
        try:
            answer = self.create(script.names, script.kind, source=script.source, properties=properties)
        except Lost:
            raise
        except (Stop, ValueError):
            del self.sent[script.path]
            self.lost = None
            self.settle(script.path, "create_refused")
            raise
        self.lost = None
        details = {key: answer[key] for key in ("unverified_properties", "not_replicated") if answer.get(key)}
        if partial(answer):  # this editor shows the script, which says nothing about the others
            self.details[script.path] = {**details, "delivery": "partial", "reason": PART,
                                         "warnings": answer.get("warnings") or []}
            raise Stop(f"{script.path}: {PART}")
        if answer.get("path", script.instance) != script.instance:
            details["reason"] = (f"The editor calls it {answer['path']}: another instance got the same name meanwhile. "
                                 "Rename or delete one of them.")
        if details.get("unverified_properties"):
            details["warnings"] = answer.get("warnings") or ["Inspect unverified_properties with get_instance."]
        self.details[script.path] = details
        return details

    # --- what the place was seen holding ---

    def bind(self, script):
        """The text that left is the base of the file, also when the file was saved again since or still had the base of
        a script that the place lost."""
        with self.ws.connect() as db:
            self.ws._begin(db)
            session = self.ws.require_ready(db, self.place)
            if ((session["session"], session["epoch"]) != self.view.identity[:2]
                    or edit_owner.generation(session) != self.view.identity[4]
                    or script.path in self.ws._pending_operations(db, self.place, (script.path,))):
                return False
            key = self.place, script.path
            record = db.execute("SELECT source,hash,metadata FROM scripts WHERE place=? AND path=?", key).fetchone()
            bound = db.execute("SELECT session,instance_id FROM file_identities WHERE place=? AND path=?",
                               key).fetchone()
            if record and record["hash"] == script.sha256:
                metadata = json.loads(record["metadata"])
                instance = metadata.get("instance_id")
                if not instance or metadata.get("ambiguous"):
                    return False
                if not bound or tuple(bound) != (session["session"], instance):
                    self.ws.set_file_base(db, *key, record["source"], session["session"], instance)
                return True
            return False

    def confirm(self):
        """{path: answer} of every script that left, from the same evidence that wait_synced takes."""
        rows, seen, said = {}, {}, {}
        waiting = [path for path in self.sent if "reason" not in self.details.get(path, {})]
        delays, settled = self.host.backoff(1.0), time.monotonic() + SETTLE_SECONDS
        while waiting:
            with contextlib.suppress(sqlite3.OperationalError, bridge.WorkspaceUnavailable):
                answer = self.ws._wait_answer(self.place, waiting)
                for item in answer["files"]:
                    path, script = item["path"], self.sent[item["path"]]
                    seen[path], said[path] = item["studio_sha256"], item["detail"]
                    again, same = item["local_sha256"] != script.sha256, seen[path] == script.sha256
                    if answer["state"] != "ready" or not same and not item["confirmed"]:
                        continue
                    if path == self.lost and item["confirmed"] and answer.get("inventory_id") != self.view.identity[4]:
                        rows[path] = {"path": path, "state": "unknown",
                                      "reason": "The inventory changed after this create lost its reply. Do not repeat it."}
                        continue
                    if not item["confirmed"] and not self.bind(script):
                        continue
                    if again or item["confirmed"]:
                        rows[path] = {"path": path, "state": "created", "confirmed": True, "sha256": seen[path],
                                      **({"note": CHANGED if same else ENDINGS if self.same_code(path) else NEWER}
                                         if again else {})}
            waiting = [path for path in waiting if path not in rows]
            until = settled if waiting and all(seen.get(path) not in (None, self.sent[path].sha256)
                                               for path in waiting) else self.deadline
            if time.monotonic() >= until or self.host.CALLS.gave_up():
                break
            if waiting:
                self.host.pause(delays, until)
        for path in self.sent:
            if path in rows:
                # The bridge can settle the text, but it cannot vouch for a property such as RunContext.
                details = self.details.get(path, {})
                fields = details.get("unverified_properties")
                if isinstance(fields, list) and "Source" in fields and rows[path]["sha256"] == self.sent[path].sha256:
                    fields = [name for name in fields if name != "Source"]
                    if fields:
                        details["unverified_properties"] = fields
                    else:
                        del details["unverified_properties"], details["warnings"]
                continue
            if path == self.lost and seen.get(path) is None:
                rows[path] = {"path": path, "state": "unknown", "reason": LOST}
            else:
                if seen.get(path) is None:
                    reason = UNSEEN
                elif seen[path] == self.sent[path].sha256:
                    reason = SHOWN.format((said[path] or "it is still settling").rstrip("."))
                else:
                    reason = self.differs(path)
                rows[path] = {"path": path, "state": "created", "confirmed": False, "reason": reason}
        return {path: {**row, **self.details.get(path, {})} for path, row in rows.items()}

    def same_code(self, path):
        """Whether the place holds the text that was sent, with other line endings."""
        record = None
        with contextlib.suppress(sqlite3.OperationalError), self.ws.connect() as db:
            record = db.execute("SELECT source FROM scripts WHERE place=? AND path=?", (self.place, path)).fetchone()
        return bool(record) and bridge.same_but_line_endings(self.sent[path].source, record["source"])

    def differs(self, path):
        if self.same_code(path):
            return ("The place holds this text with other line endings. "
                    f'hold action=rebase path="{path}" with keep=studio or keep=local settles the file.')
        return "The place holds another text than the one sent. wait_synced with this path says what the file needs."


def run(host, game, place, paths, *, wait):
    if not 1 <= len(paths) <= MAX_PATHS:
        raise ValueError(f"create takes 1 to {MAX_PATHS} files in one call")
    if type(wait) not in (int, float) or not 5 <= wait <= 600:
        raise ValueError("With create, wait is the time of the whole call: 5 to 600 seconds")
    with contextlib.closing(bridge.Workspace(game.root)) as ws:
        if ws.config != game.config:
            raise ValueError("The workspace configuration changed. Restart the connector")
        try:
            batch = Batch(host, game, ws, place, wait)
        except Stop as stop:
            raise host.ToolError(f"{stop} {mcp_route.NOT_SENT} No script was created.") from stop
        scripts, rows = plan(ws, place, paths)
        stopped = None
        for index, script in enumerate(ordered(scripts.values()), 1):
            missing = next((path for path in (*script.inside, *script.requires)
                            if rows.get(path, {}).get("state") == "refused"), None)
            if stopped:
                rows[script.path] = refused(script.path, f"Not sent. {stopped}")
            elif missing:
                verb = "goes inside" if missing in script.inside else "requires"
                rows[script.path] = refused(script.path, f"It {verb} {missing}, which was not created")
            else:
                try:
                    details = batch.send(script)
                    if index < len(scripts) and details.get("unverified_properties"):
                        stopped = (f"The editor could not verify all properties of {script.instance} on creation. "
                                   "Inspect the script with get_instance. Do not create it again.")
                except bridge.WorkspaceUnavailable as error:
                    stopped = f"{error}."
                    rows[script.path] = refused(script.path, f"Not sent. {stopped}")
                except ValueError as error:
                    rows[script.path] = refused(script.path, error)
                except (Stop, RuntimeError, OSError, sqlite3.Error) as error:
                    stopped = str(error)
                    if batch.lost:
                        stopped = f"Nobody knows yet what became of {script.path}, so nothing else left. {stopped}"
                    else:
                        rows[script.path] = refused(script.path, f"Not sent. {stopped}")
        rows.update(batch.confirm())
    files = [rows[path] for path in paths]
    done = all((row.get("confirmed") is True or row.get("same_source") is True)
               and not row.get("unverified_properties") for row in files)
    return {"ok": done, "place": place,
            "source": batch.backend,
            "counts": dict(collections.Counter(row["state"] for row in files)), "files": files,
            **({"folders": batch.folders} if batch.folders else {}), **({"stopped": stopped} if stopped else {}),
            **({"note": NOTE} if batch.sent else {})}
