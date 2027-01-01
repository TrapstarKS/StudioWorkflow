"""apply with create=true: scripts that are only files yet, made in the place through a simulated editor. No Studio,
network or game."""

import contextlib
from http.server import BaseHTTPRequestHandler
import io
import itertools
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import quote

import loopback
import test_mcp_route
from studioworkflow import __main__ as cli
from studioworkflow import bridge, edit_owner, mcp, mcp_route, mcp_transport, new_scripts, observer_save
from studioworkflow.bridge import atomic_write, digest


ENDINGS = {"ModuleScript": ".luau", "LocalScript": ".local.luau"}


class Node:
    numbers = itertools.count(1)

    def __init__(self, name, kind, source=None, context="Legacy"):
        self.name, self.kind, self.source, self.context, self.children = name, kind, source, context, []
        self.identity = f"instance-{next(self.numbers)}"


class Place:
    """The DataModel behind a simulated editor, which reports every new script to the bridge."""

    def __init__(self, report):
        self.root = Node("game", "DataModel")
        self.root.children = [Node("ReplicatedStorage", "ReplicatedStorage"),
                              Node("ServerScriptService", "ServerScriptService")]
        self.report, self.requests, self.fault = report, [], None
        self.stored = lambda source: source

    @property
    def creates(self):
        return [request for request in self.requests if request["op"] == "create"]

    def made(self):
        return [".".join((*request["parent"], request["name"])) for request in self.creates]

    def find(self, path):
        node, names = self.root, []
        for name in path:
            found = [child for child in node.children if child.name == name]
            if not found:
                raise LookupError(f'{".".join(names) or "game"} has no child named "{name}"')
            names.append(name if len(found) == 1 else f"{name}~1")
            node = found[0]
        return node, ".".join(names)

    def add(self, parent, node):
        self.find(parent)[0].children.append(node)
        if node.source is not None:
            ending = ENDINGS.get(node.kind, f".{node.context.lower()}.luau")
            self.report({"path": "/".join(quote(name, safe=" ") for name in (*parent, node.name)) + ending,
                         "source": node.source,
                         "instance_path": ".".join((*parent, node.name)), "sync_status": "Bridge",
                         "metadata": {"instance_id": node.identity, "class": node.kind}})

    def get(self, request):
        node, path = self.find(request["path"])
        return {"name": node.name, "class": node.kind, "path": path, "children": len(node.children), "properties": {}}

    def create(self, request):
        self.find(request["parent"])
        context = (request.get("properties") or {}).get("RunContext", "Legacy")
        source = self.stored(request["source"]) if "source" in request else None
        self.add(request["parent"], Node(request["name"], request["class"], source, context))
        return self.get({"path": [*request["parent"], request["name"]]})


class NewScriptCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))).resolve()
        config = dict(version=1, installation_id="0123456789abcdef", port=30900, auto_sync=True,
                      places={"main": {"place_id": 1}})
        (self.root / "studio-workflow.json").write_text(json.dumps(config), encoding="utf-8")
        self.ws = bridge.Workspace(self.root)
        self.addCleanup(self.ws.close)
        self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)
        self.numbers = itertools.count()
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.dict(mcp.LIVE_EDITS, clear=True))
        self.enterContext(mock.patch.object(mcp, "process_matches", return_value=True))
        self.enterContext(mock.patch.object(mcp, "backoff", lambda *a, **k: itertools.repeat(0.01)))
        self.late = 0  # seconds the clock of the call is ahead
        self.enterContext(mock.patch.object(new_scripts, "time", SimpleNamespace(
            time=lambda: time.time() + self.late, monotonic=lambda: time.monotonic() + self.late)))
        self.held = self.enterContext(mock.patch.object(
            observer_save, "_held", side_effect=lambda path: path.name == "tc-main.observer.lock"))
        self.place = Place(lambda record: self.post("/changes", scripts=[record]))
        self.connect()

    def connect(self):
        self.server = loopback.Server(("127.0.0.1", 0), self.handler())
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.join("tc2a1234-s1")

    def join(self, session, *scripts, **status):
        self.session = session
        self.snapshot(*scripts)
        record = dict(alias="main", place_id=1, state="live", mode="edit", pid=42, lifetime_lock=True, session=session,
                      epoch=1, started=1.0, updated=time.time(), api_port=self.server.server_port) | status
        (self.ws.state / "tc-main.json").write_text(json.dumps(record), encoding="utf-8")

    def post(self, route, **fields):
        return self.ws.receive(route, dict(place_id=1, session=self.session, epoch=1, mode="Edit", protocol_version=3,
                                           request_id=str(next(self.numbers))) | fields)

    def snapshot(self, *scripts):
        name = f"{self.session}-snap1"
        self.post("/snapshot/start", count=len(scripts), snapshot_id=name)
        if scripts:
            self.post("/snapshot/batch", snapshot_id=name, scripts=list(scripts))
        self.post("/snapshot/finish", snapshot_id=name)
        self.post("/heartbeat")

    def handler(self):
        case = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                case.place.requests.append(request)
                fault = case.place.fault and case.place.fault(request)
                status, answer = fault if isinstance(fault, tuple) else (200, None)
                try:
                    answer = answer or getattr(case.place, request["op"])(request)
                except LookupError as error:
                    status, answer = 400, {"error": str(error)}
                if fault == "cut":
                    return
                if request["op"] == "create" and status == 200:
                    answer = {**answer, "ok": False, "local_ok": True, "server_confirmed": False, "delivery": {
                        "status": "unconfirmed", "batches": [], "retry_safe": False}}
                body = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *arguments):
                pass
        return Handler

    def after_create(self, outcome=None):
        """A fault that ends the time of the call with the first create, so that nothing here waits for the clock."""
        def fault(request):
            if request["op"] == "create":
                self.late = 1000
                return outcome
        return fault

    def save(self, path, source="return 1\n"):
        atomic_write(self.ws.work_file("main", path), source)
        return path

    def apply(self, *paths, **options):
        answer = mcp.call_tool(self.game, "apply", {"place": "main", "paths": list(paths), "create": True, **options})
        self.assertEqual([row["path"] for row in answer["files"]], list(dict.fromkeys(paths)))
        return answer

    def states(self, answer):
        return {row["path"]: row["state"] for row in answer["files"]}

    def reason(self, answer, path):
        return next(row for row in answer["files"] if row["path"] == path)["reason"]

    def base(self, path):
        with self.ws.connect() as db:
            row = db.execute("SELECT source FROM file_bases WHERE place='main' AND path=?", (path,)).fetchone()
        return row and row["source"]


SHOP, ITEMS, MAIN = ("ReplicatedStorage/Game/Shop.luau", "ReplicatedStorage/Game/Shop/Items.luau",
                     "ServerScriptService/Main.server.luau")


class Creation(NewScriptCase):
    def three(self):
        return self.save(ITEMS, "return {}\n"), self.save(MAIN, "print(1)\n"), self.save(SHOP, "return 2\n")

    def test_a_parent_its_child_and_a_script_are_made_once_and_confirmed(self):
        paths = self.three()
        answer = self.apply(*paths)
        self.assertIs(answer["ok"], True)
        self.assertEqual((answer["source"], answer["counts"]), ("observer", {"created": 3}))
        for row in answer["files"]:
            local = bridge.read_text(self.ws.work_file("main", row["path"]))
            self.assertEqual((row["confirmed"], row["sha256"]), (True, digest(local)))
            self.assertEqual(self.base(row["path"]), local)
        self.assertEqual(answer["folders"], [{"path": "ReplicatedStorage.Game", "state": "created"}])
        self.assertEqual(self.place.made(), ["ServerScriptService.Main", "ReplicatedStorage.Game",
                                             "ReplicatedStorage.Game.Shop", "ReplicatedStorage.Game.Shop.Items"])
        kinds = {request["name"]: (request["class"], request.get("properties")) for request in self.place.creates}
        self.assertEqual(kinds, {"Main": ("Script", {"RunContext": "Server"}), "Game": ("Folder", None),
                                 "Shop": ("ModuleScript", None), "Items": ("ModuleScript", None)})
        self.assertEqual(self.ws.verify("main")["inventory"]["state"], "updating", "this editor may have more to send")
        self.post("/heartbeat")
        self.assertIs(self.ws.verify("main")["in_sync"], True)
        self.assertIn("studio action=saved", answer["note"])
        self.assertEqual([event["kind"] for event in self.ws.history("main", SHOP)["events"]], ["added", "create_sent"])

        again = self.apply(*paths)
        self.assertIs(again["ok"], True)
        self.assertEqual(again["counts"], {"already_exists": 3})
        self.assertEqual(len(self.place.creates), 4)

    def test_a_created_script_takes_later_edits_like_any_other(self):
        self.apply(self.save(MAIN, "print(1)\n"))
        self.save(MAIN, "print(2)\n")
        self.assertEqual(self.ws.queue_apply("main", MAIN)["state"], "queued")

    def test_every_ending_gives_its_class(self):
        paths = [self.save(f"ReplicatedStorage/{name}") for name in (
            "A.luau", "B.local.luau", "C.legacy.luau", "D.server.luau", "E.client.luau", "F.plugin.luau")]
        self.assertEqual(self.apply(*paths)["counts"], {"created": 6})
        self.assertEqual([(request["class"], request.get("properties")) for request in self.place.creates], [
            ("ModuleScript", None), ("LocalScript", None), ("Script", None), ("Script", {"RunContext": "Server"}),
            ("Script", {"RunContext": "Client"}), ("Script", {"RunContext": "Plugin"})])

    def test_an_encoded_name_keeps_its_characters(self):
        self.apply(self.save("ReplicatedStorage/%5BShop%5D/Caf%C3%A9.luau"))
        self.assertEqual(self.place.made(), ["ReplicatedStorage.[Shop]", "ReplicatedStorage.[Shop].Caf\u00e9"])

    def test_a_file_with_crlf_is_the_same_text_in_the_place(self):
        text = "local a = 1\r\nreturn a\r\n"
        self.apply(self.save(MAIN, text))
        self.assertEqual(self.place.creates[0]["source"], text)
        self.assertEqual(self.base(MAIN), text)
        self.post("/heartbeat")
        checked = self.ws.verify("main")
        self.assertEqual((checked["in_sync"], checked["differing"]), (True, []))

    def test_a_place_that_changes_the_line_endings_is_told_and_later_saves_are_sent(self):
        self.place.stored = lambda source: source.replace("\r\n", "\n")
        self.place.fault = self.after_create()
        answer = self.apply(self.save(MAIN, "print(1)\r\n"))
        self.assertEqual(answer["files"][0], {"path": MAIN, "state": "created", "confirmed": True,
                                              "sha256": digest("print(1)\n"), "note": new_scripts.ENDINGS})
        self.assertEqual(self.base(MAIN), "print(1)\n")
        self.save(MAIN, "print(2)\n")
        self.assertEqual(self.ws.queue_apply("main", MAIN)["state"], "queued")

    def test_a_place_no_editor_can_write_says_the_reason_and_creates_nothing(self):
        path = self.save(MAIN)
        view = edit_owner.View("unverified")
        with mock.patch.object(new_scripts, "READY_SECONDS", 0), \
                mock.patch.object(new_scripts.edit_owner, "read", return_value=view), \
                self.assertRaises((mcp.ToolError, ValueError)) as refused:
            self.apply(path)
        self.assertIn(str(edit_owner.refusal(view)), str(refused.exception))
        self.assertIn("No script was created.", str(refused.exception))

    def test_a_save_during_the_call_becomes_an_edit_of_the_new_script(self):
        self.save(MAIN, "print(1)\n")
        self.place.fault = lambda request: request["op"] == "create" and self.save(MAIN, "print(2)\n") and None
        answer = self.apply(MAIN)
        self.assertEqual(answer["files"][0], {"path": MAIN, "state": "created", "confirmed": True,
                                              "sha256": digest("print(1)\n"), "note": new_scripts.CHANGED})
        self.assertEqual(self.base(MAIN), "print(1)\n")
        self.assertEqual(self.ws.queue_apply("main", MAIN)["state"], "queued")

    def test_a_newer_text_that_is_already_in_the_place_is_confirmed(self):
        first, second = self.save("ReplicatedStorage/A.luau"), self.save("ReplicatedStorage/B.luau")

        def saved_again(request):
            if request["op"] == "create" and request["name"] == "B":
                self.save(first, "return 2\n")
                node = self.place.find(["ReplicatedStorage", "A"])[0]
                self.post("/changes", scripts=[{
                    "path": first, "source": "return 2\n", "instance_path": "ReplicatedStorage.A",
                    "sync_status": "Bridge", "metadata": {"instance_id": node.identity, "class": node.kind}}])
        self.place.fault = saved_again
        answer = self.apply(first, second)
        self.assertIs(answer["ok"], True)
        self.assertEqual(answer["files"][0], {"path": first, "state": "created", "confirmed": True,
                                              "sha256": digest("return 2\n"), "note": new_scripts.NEWER})

    def test_a_text_seen_while_the_place_is_not_ready_is_not_called_another_text(self):
        report = self.place.report

        def refreshing(record):
            report(record)
            with self.ws.connect() as db:
                db.execute("UPDATE sessions SET complete=0")
            self.late = 1000
        self.place.report = refreshing
        answer = self.apply(self.save(MAIN))
        self.assertEqual((answer["ok"], answer["files"][0]["confirmed"]), (False, False))
        self.assertIn("could not confirm it yet: Receiving", self.reason(answer, MAIN))
        self.assertNotIn("rebase", self.reason(answer, MAIN))

    def test_a_script_deleted_in_the_place_can_be_made_again_from_its_file(self):
        self.place.add(["ServerScriptService"], Node("Main", "Script", "print(1)\n", "Server"))
        self.save(MAIN, "print(2)\n")
        self.place.find(["ServerScriptService"])[0].children.clear()
        self.post("/changes", scripts=[], deleted=[MAIN])
        self.assertEqual(self.ws.wait_probe({"place": "main", "paths": [MAIN]})["files"][0]["state"], "blocked")
        self.assertIs(self.apply(MAIN)["ok"], True)
        self.assertEqual(self.base(MAIN), "print(2)\n")
        self.save(MAIN, "print(3)\n")
        self.assertEqual(self.ws.queue_apply("main", MAIN)["state"], "queued")

    def test_the_command_line_makes_them_too(self):
        path, output = self.save(MAIN), io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main(["--root", str(self.root), "call", "apply", "--json",
                             json.dumps({"place": "main", "paths": [path], "create": True})])
        self.assertEqual((code, json.loads(output.getvalue())["counts"]), (0, {"created": 1}))


class Refusals(NewScriptCase):
    def test_a_pending_edit_cannot_be_reported_as_already_in_sync_or_recreated(self):
        first = "print(1)\n"
        self.place.add(["ServerScriptService"], Node("Main", "Script", first, "Server"))
        self.save(MAIN, "print(2)\n")
        operation = self.ws.queue_apply("main", MAIN)["id"]
        self.post("/heartbeat")
        self.save(MAIN, first)
        existing = self.apply(MAIN)
        self.assertFalse(existing["ok"])
        self.assertIn(operation, self.reason(existing, MAIN))
        self.place.find(["ServerScriptService"])[0].children.clear()
        self.post("/changes", deleted=[MAIN])
        self.save(MAIN)
        missing = self.apply(MAIN)
        self.assertFalse(missing["ok"])
        self.assertIn(operation, self.reason(missing, MAIN))
        self.assertEqual(self.place.creates, [])

    def test_two_files_that_name_one_script_are_both_refused(self):
        both = self.save("ReplicatedStorage/A.luau"), self.save("ReplicatedStorage/A.server.luau")
        answer = self.apply(*both, self.save("ReplicatedStorage/B.luau"))
        self.assertEqual(list(self.states(answer).values()), ["refused", "refused", "created"])
        for path in both:
            self.assertIn(", ".join(both), self.reason(answer, path))
        self.assertEqual(self.place.made(), ["ReplicatedStorage.B"])

    def test_a_script_that_is_there_with_other_line_endings_has_the_same_source(self):
        self.apply(self.save(MAIN, "print(1)\n"))
        self.save(MAIN, "print(1)\r\n")
        self.assertEqual(self.apply(MAIN)["files"], [{"path": MAIN, "state": "already_exists", "same_source": True}])

    def test_a_sibling_with_the_name_is_never_doubled(self):
        self.place.add(["ReplicatedStorage"], Node("Shop", "Folder"))
        shop, items = self.save("ReplicatedStorage/Shop.luau"), self.save("ReplicatedStorage/Shop/Items.luau")
        answer = self.apply(shop, items)
        self.assertIn("already has a Folder named ReplicatedStorage.Shop", self.reason(answer, shop))
        self.assertIn(f"goes inside {shop}", self.reason(answer, items))
        self.assertEqual((answer["ok"], self.place.creates), (False, []))
        self.assertNotIn("note", answer)

    def test_a_name_that_differs_only_in_case_is_refused(self):
        self.place.add(["ReplicatedStorage"], Node("Tools", "Folder"))
        self.place.add(["ReplicatedStorage", "Tools"], Node("Axe", "ModuleScript", "return 1\n"))
        self.place.add(["ReplicatedStorage"], Node("Shop", "ModuleScript", "return 1\n"))
        for path in ("ReplicatedStorage/shop.luau", "ReplicatedStorage/tools/Bow.luau"):
            with self.subTest(path=path), mock.patch.object(bridge.Workspace, "_spelled", return_value=True):
                self.save(path)
                self.assertEqual(self.apply(path)["counts"], {"refused": 1})
        self.assertEqual(self.place.creates, [])

    def test_a_path_spelled_another_way_than_the_file_is_refused(self):
        self.save("ReplicatedStorage/Shop.luau")
        self.assertEqual(self.apply("ReplicatedStorage/shop.luau")["counts"], {"refused": 1})
        self.assertEqual(self.place.requests, [])

    def test_a_file_over_the_limit_is_refused(self):
        with mock.patch.object(new_scripts.saved_content, "MAX_SOURCE_CHARS", 3):
            self.assertIn("more than 3 characters", self.reason(self.apply(self.save(MAIN)), MAIN))
        self.assertEqual(self.place.creates, [])

    def test_a_folder_name_that_two_instances_have_is_refused(self):
        for _ in range(2):
            self.place.add(["ReplicatedStorage"], Node("Shop", "Folder"))
        answer = self.apply(self.save("ReplicatedStorage/Shop/Items.luau"))
        self.assertIn("more than one ReplicatedStorage.Shop", self.reason(answer, "ReplicatedStorage/Shop/Items.luau"))
        self.assertEqual(self.place.creates, [])

    def test_a_script_file_is_never_replaced_by_a_folder(self):
        self.save(SHOP)
        answer = self.apply(self.save(ITEMS))
        self.assertIn(f"goes inside {SHOP}", self.reason(answer, ITEMS))
        self.assertEqual(self.place.made(), ["ReplicatedStorage.Game"])

    def test_paths_that_no_script_can_have(self):
        for path, said in (("ReplicatedStorage/A.txt", "extension"), ("ReplicatedStorage/A~2.luau", "canonical"),
                           ("ReplicatedStorage/A%7E2.luau", "siblings"), ("Players/A.luau", "one of these services"),
                           ("A.luau", "one of these services"), ("ReplicatedStorage/../A.luau", "stay inside"),
                           ("ReplicatedStorage/Missing.luau", "no file")):
            with self.subTest(path=path):
                if said not in ("stay inside", "no file"):
                    self.save(path)
                self.assertIn(said, self.reason(self.apply(path), path))
        self.assertEqual(self.place.requests, [])

    def test_a_file_that_is_gone_deletes_nothing(self):
        self.apply(self.save(MAIN))
        self.ws.work_file("main", MAIN).unlink()
        answer = self.apply(MAIN)
        self.assertEqual((answer["files"][0]["state"], answer["files"][0]["same_source"]), ("already_exists", False))
        self.assertEqual({request["op"] for request in self.place.requests}, {"get", "create"})

    def test_a_package_that_another_place_owns_gets_no_script(self):
        self.place.report = lambda record: self.post("/changes", scripts=[{**record, "metadata": {
            **record["metadata"], "package": {"root": "ReplicatedStorage/Kit", "id": "7"}}}])
        self.place.add(["ReplicatedStorage"], Node("Kit", "Model"))
        self.place.add(["ReplicatedStorage", "Kit"], Node("Core", "ModuleScript", "return 1\n"))
        path = self.save("ReplicatedStorage/Kit/New.luau")
        config = {**self.game.config, "package_owner": "other"}
        self.enterContext(mock.patch.object(bridge, "read_config", return_value=config))
        with mock.patch.object(self.game, "config", config):
            self.assertIn("edit it in place 'other'", self.reason(self.apply(path), path))
        self.assertEqual(self.place.creates, [])

    def test_a_held_file_stays_here(self):
        self.save(MAIN)
        with self.ws.connect() as db:
            db.execute("INSERT INTO leases VALUES('main',?,0)", (MAIN,))
        self.assertIn("hold action=release", self.reason(self.apply(MAIN), MAIN))
        self.assertEqual(self.place.creates, [])

    def test_a_hold_or_a_save_during_the_call_keeps_that_script_here(self):
        first, held, saved = [self.save(f"ReplicatedStorage/{name}.luau") for name in "ABC"]

        def meanwhile(request):
            if request["op"] == "create":
                self.place.fault = None
                self.save(saved, "return 2\n")
                with self.ws.connect() as db:
                    db.execute("INSERT INTO leases VALUES('main',?,0)", (held,))
        self.place.fault = meanwhile
        answer = self.apply(first, held, saved)
        self.assertEqual(list(self.states(answer).values()), ["created", "refused", "refused"])
        self.assertIn("hold action=release", self.reason(answer, held))
        self.assertIn("changed during the call", self.reason(answer, saved))
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A"])

    def test_a_pause_stops_every_script_before_and_during_the_call(self):
        paths = self.save("ReplicatedStorage/A.luau"), self.save("ReplicatedStorage/B.luau")
        self.ws.set_outbound_paused(True, "manual", "main")
        with self.assertRaisesRegex(ValueError, "paused.*Nothing was sent"):
            self.apply(*paths)
        self.assertEqual(self.place.requests, [])
        self.ws.set_outbound_paused(False, place="main")

        def pause(request):
            if request["op"] == "create":
                self.ws.set_outbound_paused(True, place="main")
        self.place.fault = pause
        answer = self.apply(*paths)
        self.assertEqual(list(self.states(answer).values()), ["created", "refused"])
        self.assertIn("paused", answer["stopped"])
        self.assertEqual(len(self.place.creates), 1)

    def test_a_pause_during_the_call_stops_a_folder_too(self):
        first, inner = self.save("ReplicatedStorage/A.luau"), self.save("ReplicatedStorage/New/X.luau")
        self.place.fault = lambda request: (
            request["op"] == "create" and self.ws.set_outbound_paused(True, place="main") and None)
        answer = self.apply(first, inner)
        self.assertEqual(list(self.states(answer).values()), ["created", "refused"])
        self.assertEqual((self.place.made(), "folders" in answer), (["ReplicatedStorage.A"], False))

    def test_nothing_leaves_without_one_ready_editor(self):
        self.save(MAIN)
        for update, status, said in (("mode='Play'", {}, "in Play"), ("heartbeat=1", {}, "No editor has"),
                                     ("mode='Edit'", {"mode": "read-only"}, "read-only")):
            with self.subTest(update=update), self.ws.connect() as db:
                self.join("tc2a1234-s1", **status)
                db.execute(f"UPDATE sessions SET {update}")
                db.commit()
                with self.assertRaisesRegex(mcp.ToolError, f"{said}.*Nothing was sent"):
                    self.apply(MAIN)
        self.assertEqual(self.place.requests, [])

    def test_only_a_call_that_asks_creates(self):
        self.save(MAIN)
        call = {"place": "main", "paths": [MAIN]}
        for arguments, said in ((call, "create=true"), ({**call, "create": False}, "create=true"),
                                ({"place": "main", "path": MAIN}, "create=true and paths"),
                                ({**call, "create": True, "force": True}, "never replaces"),
                                ({**call, "create": "true"}, "boolean"),
                                ({**call, "create": True, "wait": 1}, "5 to 600")):
            with self.subTest(arguments=arguments), self.assertRaisesRegex((mcp.ToolError, ValueError), said):
                mcp.call_tool(self.game, "apply", arguments)
        self.assertEqual(self.place.requests, [])
        self.assertFalse(mcp_transport.retry_safe("apply", {**call, "create": True}))

    def test_a_client_that_fills_every_field_still_applies_one_file(self):
        with mock.patch.object(self.game, "cli", return_value={"state": "queued"}) as cli:
            mcp.call_tool(self.game, "apply", {"place": "main", "path": MAIN, "paths": [], "create": False})
        self.assertEqual(cli.call_args.args[:5], ("apply", "--place", "main", "--path", MAIN))


class Order(NewScriptCase):
    def test_a_module_goes_before_the_scripts_that_require_it(self):
        user = self.save("ReplicatedStorage/A.luau", "return require(script.Parent.Z)\n")
        module = self.save("ReplicatedStorage/Z.luau")
        self.apply(user, module)
        self.assertEqual(self.place.made(), ["ReplicatedStorage.Z", "ReplicatedStorage.A"])

    def test_a_script_never_goes_before_the_one_it_is_inside(self):
        shop = self.save("ReplicatedStorage/Shop.luau", "return require(script.Parent.Lib.Deep.Z)\n")
        items, module = self.save("ReplicatedStorage/Shop/Items.luau"), self.save("ReplicatedStorage/Lib/Deep/Z.luau")
        self.assertIs(self.apply(items, shop, module)["ok"], True)
        self.assertEqual(self.place.made()[-3:], ["ReplicatedStorage.Lib.Deep.Z", "ReplicatedStorage.Shop",
                                                  "ReplicatedStorage.Shop.Items"])

    def test_a_parent_that_requires_its_child_and_a_cycle_still_go(self):
        parent = self.save("ReplicatedStorage/Shop.luau", "return require(script.Items)\n")
        child = self.save("ReplicatedStorage/Shop/Items.luau", "return require(script.Parent.Parent.Other)\n")
        other = self.save("ReplicatedStorage/Other.luau", "return require(script.Parent.Shop)\n")
        self.assertIs(self.apply(child, other, parent)["ok"], True)
        made = self.place.made()
        self.assertLess(made.index("ReplicatedStorage.Shop"), made.index("ReplicatedStorage.Shop.Items"))

    def test_a_script_waits_for_a_module_that_was_not_made(self):
        user = self.save("ReplicatedStorage/A.luau", "return require(script.Parent.Z)\n")
        module = self.save("ReplicatedStorage/Z.luau")
        alone = self.apply(user)
        self.assertIn(f"requires {module}, which exists only as a local file", self.reason(alone, user))
        self.place.fault = lambda request: request["op"] == "create" and (400, {"error": "not now"})
        answer = self.apply(user, module)
        self.assertIn("The editor refused it: not now", self.reason(answer, module))
        self.assertIn(f"requires {module}, which was not created", self.reason(answer, user))
        self.assertEqual(self.place.made(), ["ReplicatedStorage.Z"])

    def test_an_edit_that_requires_a_new_script_leaves_after_it(self):
        user = "ReplicatedStorage/A.luau"
        self.place.add(["ReplicatedStorage"], Node("A", "ModuleScript", "return 1\n"))
        module = self.save("ReplicatedStorage/Z.luau")
        self.save(user, "return require(script.Parent.Z)\n")

        def saved():
            self.ws.wait_probe({"place": "main", "paths": [user]})
            with self.ws.connect() as db:
                return db.execute("SELECT count(*) FROM operations WHERE path=?", (user,)).fetchone()[0]

        self.assertEqual(saved(), 0)
        self.assertIs(self.apply(module)["ok"], True)
        self.assertEqual(saved(), 1)


class Doubt(NewScriptCase):
    def setUp(self):
        super().setUp()
        self.paths = [self.save(f"ReplicatedStorage/{name}.luau") for name in "ABC"]

    def test_a_lost_answer_stops_the_call_and_is_never_sent_again(self):
        self.place.fault = self.after_create("cut")
        with mock.patch.object(self.place, "create", side_effect=lambda request: {}):
            answer = self.apply(*self.paths)
        self.assertEqual(list(self.states(answer).values()), ["unknown", "refused", "refused"])
        self.assertIn("get_instance", self.reason(answer, self.paths[0]))
        self.assertIn(self.paths[0], answer["stopped"])
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A"])
        self.assertIs(answer["ok"], False)

        # A second call right after it may meet the first create still on its way.
        self.place.fault, now = None, self.late
        self.late = 0
        answer = self.apply(*self.paths)
        self.assertEqual(list(self.states(answer).values()), ["refused", "created", "created"])
        self.assertIn("its end is not known", self.reason(answer, self.paths[0]))
        self.late = now
        self.assertEqual(self.apply(*self.paths)["counts"], {"created": 1, "already_exists": 2})

    def test_a_lost_answer_is_not_sent_again_while_there_is_time(self):
        self.place.fault = lambda request: request["op"] == "create" and "cut"
        look = bridge.Workspace._wait_answer

        def waited(*arguments):
            self.late = 1000
            return look(*arguments)
        with mock.patch.object(self.place, "create", side_effect=lambda request: {}), \
                mock.patch.object(bridge.Workspace, "_wait_answer", waited):
            answer = self.apply(*self.paths)
        self.assertEqual(list(self.states(answer).values()), ["unknown", "refused", "refused"])
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A"])

    def test_a_session_that_ended_during_the_edit_says_nothing_about_it(self):
        def ended(*arguments, **fields):
            self.late = 1000
            return {"path": "ReplicatedStorage.A", "delivery": {"status": "session_ended"}}
        with mock.patch.object(mcp, "live_write", side_effect=ended) as sent:
            answer = self.apply(*self.paths)
        self.assertEqual(list(self.states(answer).values()), ["unknown", "refused", "refused"])
        sent.assert_called_once()

    def test_a_cancelled_call_sends_nothing_else(self):
        def cancel(request):
            if request["op"] == "create":
                mcp.CALLS.cancel("call")
        self.place.fault = cancel
        self.assertTrue(mcp.CALLS.begin("call"))
        answer = self.apply(*self.paths)
        self.assertEqual(self.states(answer)[self.paths[1]], "refused")
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A"])

    def test_two_calls_at_once_never_make_the_same_folder_or_script(self):
        path, inner = self.save("ReplicatedStorage/New/X.luau"), []

        def meanwhile(request):
            if request["op"] == "create":
                inner.append(self.apply(path)["files"][0])
        self.place.fault = meanwhile
        self.assertEqual(self.apply(path)["counts"], {"created": 1})
        self.assertEqual([row["state"] for row in inner], ["refused", "refused"])
        for row in inner:
            self.assertIn("its end is not known", row["reason"])
        self.assertEqual(self.place.made(), ["ReplicatedStorage.New", "ReplicatedStorage.New.X"])

    def test_concurrent_calls_cannot_create_different_classes_with_the_same_name(self):
        sibling, inner = self.save("ReplicatedStorage/A.local.luau"), []

        def meanwhile(request):
            if request["op"] == "create":
                self.place.fault = None
                inner.append(self.apply(sibling))
        self.place.fault = meanwhile
        self.apply(self.paths[0])
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A"])
        self.assertIn("its end is not known", self.reason(inner[0], sibling))

    def test_invalid_reply_after_dispatch_is_unknown_and_keeps_the_reservation(self):
        def broken(*args, **kwargs):
            self.late = 1000
            raise ValueError("invalid reply")

        with mock.patch.object(mcp, "live_write", side_effect=broken) as sent:
            result = self.apply(*self.paths)
        self.assertEqual(list(self.states(result).values()), ["unknown", "refused", "refused"])
        sent.assert_called_once()
        self.late = 0
        self.assertIn("its end is not known", self.reason(self.apply(self.paths[0]), self.paths[0]))
        self.assertEqual(self.place.creates, [])

    def test_a_lost_answer_is_settled_by_seeing_the_script_in_the_place(self):
        self.place.fault = lambda request: request["op"] == "create" and "cut"
        answer = self.apply(*self.paths)
        self.assertEqual(list(self.states(answer).values()), ["created", "refused", "refused"])
        self.assertIs(answer["files"][0]["confirmed"], True)
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A"])
        self.place.fault = None
        self.assertEqual(self.apply(*self.paths)["counts"], {"already_exists": 1, "created": 2})

    def test_an_edit_that_the_editor_did_not_send_whole_is_not_confirmed_and_stops_the_call(self):
        path = self.save("ReplicatedStorage/New/X.luau")
        said = ["Team Create reported a warning during the edit."]

        def unsent(game, place, operation, **fields):
            answer = write(game, place, operation, **fields)
            return {**answer, "delivery": {**answer["delivery"], "status": "partial"}, "warnings": said}
        write = mcp.live_write
        with mock.patch.object(mcp, "live_write", side_effect=unsent):
            answer = self.apply(self.paths[0], self.paths[1])
            folder = self.apply(path)
        row = answer["files"][0]
        self.assertEqual((row["state"], row["confirmed"], row["delivery"], row["warnings"]),
                         ("created", False, "partial", said))
        self.assertEqual((answer["ok"], self.states(answer)[self.paths[1]]), (False, "refused"))
        self.assertIn("did not reach Team Create", answer["stopped"])
        self.assertEqual(folder["folders"], [{"path": "ReplicatedStorage.New", "state": "created",
                                              "delivery": "partial", "warnings": said}])
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A", "ReplicatedStorage.New"])

    def test_a_folder_that_someone_else_made_too_gets_no_script(self):
        path = self.save("ReplicatedStorage/New/X.luau")

        def doubled(request):
            if request["op"] == "create":
                self.place.add(["ReplicatedStorage"], Node("New", "Folder"))
        self.place.fault = doubled
        self.assertIn("Another ReplicatedStorage.New appeared", self.reason(self.apply(path), path))
        self.assertEqual(self.place.made(), ["ReplicatedStorage.New"])

    def test_a_folder_in_doubt_stops_the_call(self):
        path = self.save("ReplicatedStorage/New/X.luau")
        self.place.fault = lambda request: request["op"] == "create" and "cut"
        answer = self.apply(path)
        self.assertEqual(answer["folders"], [{"path": "ReplicatedStorage.New", "state": "unknown"}])
        self.assertIn("ReplicatedStorage.New", self.reason(answer, path))
        self.assertEqual(self.place.made(), ["ReplicatedStorage.New"])

    def test_an_observer_that_started_nothing_is_asked_again(self):
        busy = [(400, {"error": "Sync bridge unavailable or refreshing. No operation started."}),
                (503, {"error": "Observer queue full or closed; no operation started"})]
        self.place.fault = lambda request: busy.pop() if busy and request["op"] == "create" else None
        self.assertEqual(self.apply(self.paths[0])["counts"], {"created": 1})
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A"] * 3)

    def test_a_request_taken_as_the_queue_gave_up_on_it_is_not_sent_again(self):
        def late(request):
            if request["op"] == "create":
                self.place.create(request)
                return 503, {"error": "Observer queue timed out."}
        self.place.fault = late
        answer = self.apply(*self.paths)
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A"])
        self.assertEqual(list(self.states(answer).values()), ["created", "refused", "refused"])
        self.assertIs(answer["files"][0]["confirmed"], True)

    def test_a_time_out_inside_the_observer_is_not_a_refusal(self):
        self.place.fault = self.after_create((504, {"error": "Delivery unknown."}))
        self.assertEqual(self.apply(self.paths[0])["counts"], {"unknown": 1})
        self.assertEqual(len(self.place.creates), 1)

    def test_an_error_nobody_expected_is_a_doubt_too(self):
        def broken(*arguments, **fields):
            self.late = 1000
            raise OSError("handle is closed")
        with mock.patch.object(mcp, "live_write", side_effect=broken) as sent:
            answer = self.apply(*self.paths)
        self.assertEqual(list(self.states(answer).values()), ["unknown", "refused", "refused"])
        sent.assert_called_once()

    def test_a_new_session_in_the_middle_stops_the_call(self):
        def reconnect(request):
            if request["op"] == "create":
                self.place.fault = None
                self.post("/disconnect")
                self.join("tc2a1234-s2")
        self.place.fault = reconnect
        answer = self.apply(*self.paths)
        self.assertEqual(len(self.place.creates), 1)
        self.assertEqual(self.states(answer)[self.paths[0]], "unknown")
        self.assertEqual(self.states(answer)[self.paths[1]], "refused")

    def test_a_new_session_between_two_scripts_gets_none_of_the_rest(self):
        def reconnect(request):
            if request["op"] == "get" and request["path"][-1] == "B":
                self.place.fault = None
                self.post("/disconnect")
                self.join("tc2a1234-s2", {
                    "path": self.paths[0], "source": "return 1\n", "instance_path": "ReplicatedStorage.A",
                    "sync_status": "Bridge", "metadata": {"instance_id": "instance-new", "class": "ModuleScript"}})
        self.place.fault = reconnect
        answer = self.apply(*self.paths)
        self.assertEqual(list(self.states(answer).values()), ["created", "refused", "refused"])
        self.assertIn("changed editors", answer["stopped"])
        self.assertIs(answer["files"][0]["confirmed"], True)
        self.assertEqual(self.place.made(), ["ReplicatedStorage.A"])

    def test_the_end_of_the_time_leaves_the_rest_for_another_call(self):
        self.place.fault = self.after_create()
        answer = self.apply(*self.paths)
        self.assertEqual(list(self.states(answer).values()), ["created", "refused", "refused"])
        self.assertIn("Call again with the same paths", answer["stopped"])


class OpenStudio(NewScriptCase):
    def setUp(self):
        super().setUp()
        (self.ws.state / "tc-main.json").unlink()
        self.held.side_effect = lambda path: False
        self.post("/disconnect")
        self.session = "plugin-a"
        self.snapshot()
        self.enterContext(mock.patch.object(mcp_route, "studio_running", return_value=True))
        self.game._studio = self.window = test_mcp_route.FakeStudio(1, self.answer)

    def answer(self, request):
        self.place.requests.append(request)
        try:
            return {"ok": True, "result": getattr(self.place, request["op"])(request)}
        except LookupError as error:
            return {"ok": False, "error": str(error), "restored": True}

    def test_the_window_that_has_the_place_makes_them(self):
        paths = self.save(SHOP), self.save(ITEMS)
        answer = self.apply(*paths)
        self.assertEqual((answer["ok"], answer["source"], answer["counts"]), (True, "studio", {"created": 2}))
        self.assertEqual(self.place.made(), ["ReplicatedStorage.Game", "ReplicatedStorage.Game.Shop",
                                             "ReplicatedStorage.Game.Shop.Items"])
        self.assertEqual({call["datamodel_type"] for call in self.window.sent}, {"Edit"})

    def test_a_window_that_does_not_answer_is_not_asked_twice(self):
        lost = self.after_create(OSError("gone"))
        self.window.answer = lambda request: lost(request) and self.place.requests.append(request) or (
            OSError("gone") if request["op"] == "create" else self.answer(request))
        answer = self.apply(self.save(MAIN))
        self.assertEqual(answer["counts"], {"unknown": 1})
        self.assertEqual(len(self.place.creates), 1)


if __name__ == "__main__":
    unittest.main()
