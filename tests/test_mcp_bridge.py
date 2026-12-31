"""The MCP server's requests to the sync bridge, against a loopback server. No real bridge is started."""

import contextlib
from http.server import BaseHTTPRequestHandler
import io
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

import loopback
from studioworkflow import __main__ as cli
from studioworkflow import bridge, bridge_ports, edit_owner, installation, mcp, mcp_bridge, supervisor


READY = edit_owner.View("ready", edit_owner.PLUGIN)
ENSURE_BRIDGE = supervisor.ensure_bridge


def item(path, state, **fields):
    return {"path": path, "state": state, "detail": "", "operation_id": None, "local_sha256": "1" * 64,
            "studio_sha256": "1" * 64, "confirmed": state == "synced", **fields}


def told(revision="r1", **fields):
    """What only a bridge of this release says of its inventory."""
    return {"inventory": {"state": "current", "age_seconds": 0.1, "revision": revision, **fields}}


def reply(*files, state="ready", done=None):
    final = all(file["state"] not in ("waiting", "pending") for file in files)
    return {"ok": True, "place": "main", "done": final if done is None else done, "timed_out": False,
            "state": state, "reason": "", "files": list(files)}


class BridgeCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))).resolve()
        self.server = loopback.Server(("127.0.0.1", 0), self.handler())
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.config = {"version": 1, "installation_id": "0123456789abcdef", "port": self.server.server_port,
                       "minimum_observer_protocol": 2, "auto_sync": True, "places": {"main": {"place_id": 1}}}
        (self.root / "studio-workflow.json").write_text(json.dumps(self.config), encoding="utf-8")
        self.game = mcp.Game(self.root)
        self.addCleanup(self.game.close)
        self.requests, self.answers, self.routes = [], [], ["poll", "wait", "wake"]
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.dict(mcp_bridge.WATCHES, clear=True))
        self.owner = self.enterContext(mock.patch.object(bridge_ports, "health_owner", return_value=("owner",)))
        self.enterContext(mock.patch.object(bridge_ports, "health_key", return_value="synthetic"))
        self.editor = self.enterContext(mock.patch.object(edit_owner, "read", return_value=READY))

    def handler(self):
        case = self

        class Handler(BaseHTTPRequestHandler):
            def respond(self, value):
                body = json.dumps(value).encode()
                self.send_response(200 if value is not None else 409)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                case.requests.append((self.path, self.headers["X-Studio-Workflow-Key"]))
                self.respond({"ok": True, **({"routes": case.routes} if case.routes else {})})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                case.requests.append((self.path, body))
                if callable(case.answers):
                    return self.respond(case.answers(body))
                self.respond(case.answers.pop(0) if len(case.answers) > 1 else case.answers[0])

            def log_message(self, *arguments):
                pass
        return Handler

    def sent(self):
        return [body for path, body in self.requests if path == "/wait"]

    def wait(self, *paths, **options):
        chosen = {"paths": list(paths)} if paths else {"path": "A.luau"}
        return mcp.tool_wait_synced(self.game, {"place": "main", **chosen, **options})


class WaitTests(BridgeCase):
    def setUp(self):
        super().setUp()
        self.poll = self.enterContext(mock.patch.object(mcp, "poll_synced", side_effect=AssertionError("polled")))
        self.enterContext(mock.patch.object(mcp, "backoff", lambda *a, **k: iter(lambda: 0.01, None)))

    def test_a_confirmed_save_answers_in_the_words_of_the_old_wait(self):
        self.answers = [reply(item("A.luau", "pending", operation_id="op")), reply(item("A.luau", "synced"))]
        result = self.wait(timeout=5)
        self.assertEqual((result["path"], result["state"]), ("A.luau", "in_sync"))
        first, second = self.sent()
        self.assertEqual((first["paths"], first["flush"], second["flush"]), (["A.luau"], True, False))
        self.assertEqual(self.requests[0], ("/health?status=0", "synthetic"))

    def test_no_editor_keeps_the_edit_and_says_so_without_an_error(self):
        self.answers = [reply(item("A.luau", "waiting_for_editor"), state="offline")]
        started = time.monotonic()
        result = self.wait(timeout=30, offline_wait=0)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(result["state"], "waiting_for_editor")
        self.assertIn("sent by itself once an editor opens", result["note"])

    def test_several_files_are_all_synced_only_when_each_one_is(self):
        self.answers = [reply(item("A.luau", "synced"), item("B.luau", "waiting_for_editor"), state="offline")]
        result = self.wait("A.luau", "B.luau", timeout=30, offline_wait=0)
        self.assertEqual({file["path"]: file["state"] for file in result["files"]},
                         {"A.luau": "in_sync", "B.luau": "waiting_for_editor"})
        self.assertIs(result["all_synced"], False)
        self.assertIs(result["offline"], True)
        self.answers = [reply(item("A.luau", "synced"), item("B.luau", "synced"))]
        self.assertIs(self.wait("A.luau", "B.luau", timeout=5)["all_synced"], True)

    def test_a_finished_wait_leaves_nothing_to_check_with_another_call(self):
        self.answers = [{**reply(item("A.luau", "synced")), **told(), "others": {"count": 0, "files": []}}]
        for result in (self.wait(timeout=5), self.wait("A.luau", timeout=5)):
            self.assertIs(result["place_in_sync"], True)
            self.assertIn("verify_sync, changes and status have nothing to add", result["done"])
        self.assertIs(self.sent()[0]["others"], True)
        broken = {"ok": False, "errors": [{"path": "A.luau", "line": 1}]}
        with mock.patch.object(self.game, "cli", return_value=broken):
            result = self.wait(timeout=5, check_syntax=True)
        self.assertEqual((result["place_in_sync"], "done" in result), (True, False), "the file still has to be fixed")
        left = [{"path": "B.luau", "state": "local_only"}]
        self.answers = [{**reply(item("A.luau", "synced")), "others": {"count": 7, "files": left}}]
        result = self.wait("A.luau", timeout=5)
        self.assertEqual((result["all_synced"], result["place_in_sync"]), (True, False))
        self.assertEqual((result["others"]["count"], result["others"]["files"]), (7, left))
        self.assertNotIn("done", result)
        # An older bridge does not say it, or cannot know that its list of scripts is whole.
        for older in ({}, {"others": None}, {"others": {"count": 0, "files": []}}):
            self.answers = [{**reply(item("A.luau", "synced")), **older}]
            result = self.wait(timeout=5)
            self.assertEqual((result["state"], result["place_in_sync"], "done" in result), ("in_sync", None, False))
            self.assertIn("does not say", result["place_unknown"])

    def test_whether_the_place_is_in_sync_is_always_answered(self):
        synced = item("A.luau", "synced")
        for answer, expected, why in (
                ({**reply(synced), **told(), "others": {"unknown": "unreadable"}}, None, "cannot be read"),
                (reply(item("A.luau", "local_only")), False, None),
                (reply(item("A.luau", "missing")), None, "no script was compared"),
                (reply(item("A.luau", "waiting"), state="play"), None, "in Play"),
                (reply(item("A.luau", "waiting_for_editor"), state="offline"), None, "no editor"),
                ({**reply(synced), **told(state="updating", updating={"scripts": 497, "before": 512, "seconds": 0.4}),
                  "others": {"unknown": "updating"}}, None, "still arriving")):
            with self.subTest(why=why):
                self.answers = [answer]
                result = self.wait("A.luau", timeout=0)
                self.assertIs(result["place_in_sync"], expected)
                self.assertNotIn("done", result)
                self.assertEqual("place_unknown" in result, why is not None)
                self.assertIn(why or "", result.get("place_unknown", ""))
        self.assertEqual((result["updating"]["scripts"], result["revision"]), (497, "r1"))

    def test_what_passes_by_itself_is_asked_again_for_a_moment(self):
        arriving = {**reply(item("A.luau", "synced")), **told(), "others": {"unknown": "updating"}}
        self.answers = [arriving, arriving, {**arriving, "others": {"count": 0, "files": []}}]
        self.assertIs(self.wait(timeout=10)["place_in_sync"], True)
        self.answers = [arriving]
        with mock.patch.object(mcp_bridge, "REST_SECONDS", 0.2):
            started = time.monotonic()
            result = self.wait(timeout=30)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((result["state"], result["place_in_sync"]), ("in_sync", None))

    def test_the_rest_of_the_place_is_not_vouched_for_by_an_editor_that_left(self):
        self.editor.return_value = edit_owner.View("recovering")
        self.answers = [{**reply(item("A.luau", "synced")), **told(), "others": {"count": 0, "files": []}}]
        result = self.wait(timeout=0.2)
        self.assertEqual((result["place_in_sync"], "done" in result), (None, False))

    def test_an_editor_that_left_right_after_the_answer_confirms_nothing(self):
        self.editor.return_value = edit_owner.View("recovering")
        self.answers = [reply(item("A.luau", "synced"))]
        result = self.wait(timeout=0.05)
        self.assertEqual(result["state"], "pending")

    def test_a_new_ready_editor_cannot_confirm_the_previous_inventory(self):
        self.editor.return_value = edit_owner.View("ready", edit_owner.PLUGIN, ("new", 2, "snap", 1, "b" * 32))
        self.answers = [{**reply(item("A.luau", "synced")), "inventory_id": "a" * 32}]
        self.assertEqual(self.wait(timeout=0.05)["state"], "pending")
        self.answers[0]["inventory_id"] = "b" * 32
        self.assertEqual(self.wait(timeout=0.2)["state"], "in_sync")

    def test_play_answers_at_once(self):
        playing = reply(item("A.luau", "waiting"), state="play")
        # The place entered Play before its first complete inventory.
        early = {**playing, "state": "refreshing",
                 "reason": "Studio is playing. Return to Edit mode for a fresh snapshot"}
        for answer in (playing, early):
            with self.subTest(state=answer["state"]):
                self.answers = [answer]
                started = time.monotonic()
                result = self.wait(timeout=30)
                self.assertLess(time.monotonic() - started, 5)
                self.assertEqual((result["state"], result["blocked_by"]), ("pending", "play"))

    def test_an_uncertain_delivery_is_named_and_not_sent_again(self):
        self.answers = [reply(item("A.luau", "blocked", operation_id="op", detail="Delivery is uncertain"))]
        with mock.patch.object(self.game, "cli", return_value={"id": "op", "state": "uncertain"}) as cli:
            result = self.wait(timeout=5)
        cli.assert_called_once_with("operation", "op")
        self.assertEqual((result["state"], result["operation"]), ("uncertain", "op"))
        self.assertIn("never sent again", result["note"])

    def test_an_edit_that_left_is_never_shown_as_waiting_to_be_sent(self):
        cases = (("waiting_for_editor", "offline", "delivered", "uncertain"),
                 ("waiting_for_editor", "offline", "uncertain", "uncertain"),
                 ("waiting_for_editor", "offline", "queued", "waiting_for_editor"),
                 ("pending", "play", "delivered", "uncertain"), ("pending", "play", "queued", "pending"),
                 ("pending", "refreshing", "delivered", "uncertain"),
                 ("pending", "ready", "delivered", "pending"), ("held", "ready", "uncertain", "uncertain"))
        for file, place, operation, expected in cases:
            with self.subTest(file=file, place=place, operation=operation), \
                    mock.patch.object(self.game, "cli", return_value={"id": "op", "state": operation}):
                self.answers = [reply(item("A.luau", file, operation_id="op"), state=place)]
                result = self.wait(timeout=0.05, offline_wait=0)
                self.assertEqual((result["state"], result["operation"]), (expected, "op"))
                self.assertEqual("never sent again" in result["note"], expected == "uncertain")

    def test_every_state_of_the_bridge_has_words(self):
        for state in ("synced", "held", "waiting_for_editor", "blocked", "package", "unbased", "local_only", "missing",
                      "waiting", "pending"):
            with self.subTest(state=state):
                answer = mcp.waited_file(self.game, "main", item("A.luau", state), False, 5)
                self.assertEqual(answer["path"], "A.luau")
                self.assertEqual(answer["state"] in ("in_sync", "applied"), state == "synced")

    def test_a_bridge_without_the_route_or_one_that_stops_answering_leaves_it_to_the_poll(self):
        polled = ([{"path": "A.luau", "state": "in_sync"}], None, None)
        self.poll.side_effect = None
        self.poll.return_value = polled
        self.routes = None
        self.assertEqual(self.wait()["state"], "in_sync")
        self.assertEqual(self.sent(), [])
        self.routes = ["wait"]
        for broken in (None, {"ok": True}, reply(item("Other.luau", "synced"))):
            with self.subTest(broken=broken):
                self.answers = [broken]
                self.assertEqual(self.wait()["state"], "in_sync")
        self.assertEqual(self.poll.call_count, 4)

    def test_the_key_goes_to_no_listener_that_does_not_hold_the_workspace(self):
        self.owner.return_value = None
        self.assertIsNone(mcp_bridge.request(self.game, "GET", "/health?status=0"))
        self.assertEqual(self.requests, [])


class RestartTests(BridgeCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(mcp_bridge, "AUTO_START", True))
        self.waited = []
        self.locked = self.enterContext(mock.patch.object(bridge_ports, "bridge_locked", return_value=False))
        self.enterContext(mock.patch.object(bridge_ports, "bind_failure", return_value=None))
        self.launch = self.enterContext(mock.patch.object(installation, "_start_direct"))
        self.enterContext(mock.patch.object(installation, "_supervisor_running", return_value=False))
        self.health = self.enterContext(mock.patch.object(installation, "bridge_health", return_value={"ok": True}))
        if hasattr(supervisor, "ensure_bridge"):
            self.enterContext(mock.patch.object(supervisor, "ensure_bridge", side_effect=self.elected))
        self.game.state.mkdir(exist_ok=True)
        (self.game.state / "bridge.lock").write_bytes(b"")

    def elected(self, workspace, timeout, held=None):
        self.waited.append(timeout)
        installation._start_direct(workspace)
        running = installation.bridge_health(workspace, 1) is not None
        return {"ok": running, "state": "online" if running else "offline", "reason": None}

    def test_a_bridge_that_stopped_starts_once_for_many_calls(self):
        gate, answers = threading.Barrier(6), []

        def ask():
            gate.wait(5)
            answers.append(mcp_bridge.ensure(self.game))

        threads = [threading.Thread(target=ask) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.launch.assert_called_once()
        self.assertEqual([answer["state"] for answer in answers if answer], ["restarted"])

    def test_two_workspaces_start_their_own(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "studio-workflow.json").write_text(json.dumps({**self.config, "installation_id": "f" * 16}),
                                                       encoding="utf-8")
            other = mcp.Game(root)
            other.state.mkdir(exist_ok=True)
            (other.state / "bridge.lock").write_bytes(b"")
            for game in (self.game, other, self.game, other):
                mcp_bridge.ensure(game)
        self.assertEqual([call.args[0].root for call in self.launch.call_args_list], [self.root, root])

    def test_a_call_that_needs_the_bridge_says_that_it_came_back(self):
        answer = mcp.call_local(self.game, "status", lambda game, a: {"ok": True}, {})
        self.assertEqual((answer["ok"], answer["bridge_start"]["state"]), (True, "restarted"))
        self.assertNotIn("bridge_start", mcp.call_local(self.game, "status", lambda game, a: {"ok": True}, {}))
        for name in ("connect", "update", "disconnect", "studio"):
            mcp_bridge.WATCHES.clear()
            mcp.call_local(self.game, name, lambda game, a: {}, {})
        self.launch.assert_called_once()

    def test_a_call_from_the_command_line_brings_the_bridge_back(self):
        with mock.patch.object(mcp_bridge, "AUTO_START", False), \
                mock.patch.dict(mcp.TOOLS, {"status": (lambda game, a: {"ok": True}, *mcp.TOOLS["status"][1:]),
                                            "explorer": (lambda game, a: {}, *mcp.TOOLS["explorer"][1:])}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            # The process ends with its answer, so this one asks for the start itself and does not wait for it.
            self.assertEqual(cli.main(["--root", str(self.root), "call", "explorer"]), 0)
            self.launch.assert_called_once()
            self.assertEqual((output.getvalue().strip(), self.waited), ("{}", [mcp.LOCAL_POLL_SECONDS]))
            mcp_bridge.WATCHES.clear()
            output.truncate(0)
            output.seek(0)
            self.assertEqual(cli.main(["--root", str(self.root), "call", "status"]), 0)
            self.assertFalse(mcp_bridge.AUTO_START)
        self.assertEqual(json.loads(output.getvalue())["bridge_start"]["state"], "restarted")
        self.assertEqual(self.waited[1:], [mcp_bridge.START_SECONDS])

    def test_it_stays_stopped_over_an_uncertain_edit_or_a_deliberate_stop(self):
        state = self.game.state
        workspace = bridge.Workspace(self.root)
        self.addCleanup(workspace.close)
        with workspace.connect() as database:
            columns = {row[1]: row for row in database.execute("PRAGMA table_info(operations)")}
            values = {"id": "op", "place": "main", "path": "A.luau", "state": "uncertain"}
            for name, row in columns.items():  # whatever else this version requires
                if name not in values and row[3] and row[4] is None:
                    values[name] = 0 if "INT" in row[2].upper() or "REAL" in row[2].upper() else ""
            database.execute(f"INSERT INTO operations({','.join(values)}) VALUES({','.join('?' * len(values))})",
                             tuple(values.values()))
        answer = mcp_bridge.ensure(self.game)
        self.assertEqual(answer["state"], "stopped")
        self.assertIn("result is unknown", answer["reason"])
        with workspace.connect() as database:
            database.execute("DELETE FROM operations")

        def marker(name, text):
            return contextlib.closing(SimpleNamespace(
                close=(state / name).unlink, wrote=(state / name).write_text(text, encoding="utf-8")))

        def stopped(**reason):
            return json.dumps({"state": "stopped", **reason, "at": time.time()})

        for name, text, reason in (("supervisor.stop", "{}", "stopped or updated"),
                                   ("supervisor.heartbeat", stopped(reason="stop_requested"), "on purpose"),
                                   ("supervisor.heartbeat", stopped(reason="shutdown"), "on purpose"),
                                   ("supervisor.heartbeat", stopped(core="rust"), "on purpose")):
            with self.subTest(name=name, text=text), marker(name, text):
                mcp_bridge.WATCHES.clear()
                self.assertIn(reason, mcp_bridge.ensure(self.game)["reason"])
        self.launch.assert_not_called()
        for reason in (None, *mcp_bridge.FAILURES):  # None: no heartbeat at all
            with self.subTest(reason=reason), (marker("supervisor.heartbeat", stopped(reason=reason)) if reason
                                               else contextlib.nullcontext()):
                mcp_bridge.WATCHES.clear()
                self.assertEqual(mcp_bridge.ensure(self.game)["state"], "restarted")

    def test_a_stop_that_ends_during_the_wait_is_not_undone(self):
        def stopped_meanwhile(workspace, timeout, **options):
            (self.game.state / "supervisor.heartbeat").write_text(
                json.dumps({"state": "stopped", "reason": "stop_requested"}), encoding="utf-8")
            return None, "timeout"

        self.locked.side_effect = lambda workspace, answers=iter((False, True)): next(answers, False)
        with mock.patch.object(supervisor, "ensure_bridge", ENSURE_BRIDGE), \
                mock.patch.object(installation, "probe_bridge", side_effect=stopped_meanwhile):
            answer = mcp_bridge.ensure(self.game, 0.5)
        self.launch.assert_not_called()
        self.assertEqual((answer["state"], answer["reason"]), ("stopped", "it was stopped on purpose"))

    def test_a_bridge_that_does_not_come_back_is_not_tried_on_every_call(self):
        self.health.return_value = None
        with mock.patch.object(mcp_bridge, "START_SECONDS", 0.05):
            first, second = mcp_bridge.ensure(self.game), mcp_bridge.ensure(self.game)
        self.assertEqual((first["state"], first), ("stopped", second))
        self.launch.assert_called_once()
        self.locked.return_value = True  # someone else started it, such as an update that ended
        self.assertIsNone(mcp_bridge.ensure(self.game))
        self.launch.assert_called_once()

    def test_a_bridge_that_is_slow_to_start_is_looked_at_again_soon(self):
        slow = {"ok": False, "state": "starting", "reason": "startup_timeout"}
        with mock.patch.object(supervisor, "ensure_bridge", return_value=slow) as elect:
            first = mcp_bridge.ensure(self.game)
            self.assertEqual((first["state"], mcp_bridge.ensure(self.game)), ("starting", first))
            self.assertTrue(mcp_bridge.just_started(self.game))
            elect.assert_called_once()
            watch = mcp_bridge.WATCHES[str(self.game.root)]
            self.assertLessEqual(watch.until - time.monotonic(), mcp_bridge.RUNNING_SECONDS)
            watch.until, self.locked.return_value = 0.0, True
            self.assertIsNone(mcp_bridge.ensure(self.game))
            elect.assert_called_once()

    def test_a_running_bridge_or_a_folder_that_never_had_one_is_left_alone(self):
        self.locked.return_value = True
        self.assertIsNone(mcp_bridge.ensure(self.game))
        mcp_bridge.WATCHES.clear()
        self.locked.return_value = False
        (self.game.state / "bridge.lock").unlink()
        self.assertIsNone(mcp_bridge.ensure(self.game))
        self.launch.assert_not_called()

    def test_a_script_that_imports_the_server_never_starts_one(self):
        with mock.patch.object(mcp_bridge, "AUTO_START", False):
            self.assertIsNone(mcp_bridge.ensure(self.game))
            self.assertFalse(mcp_bridge.due(self.game))
        self.launch.assert_not_called()


class LongListTests(BridgeCase):
    """Lists that take several requests of the bridge. Each request answers the paths it was asked, and `place` holds what
    differs from a place that is still and in sync."""

    def setUp(self):
        super().setUp()
        self.answers = self.answer
        self.asked = 0

    def answer(self, body):
        self.asked += 1
        files = [item(path, "synced", **{"class": "ModuleScript"}) for path in body["paths"]]
        return {**reply(*files), **told(), "inventory_id": "a" * 32,
                **({"others": {"count": 0, "files": []}} if body["others"] else {})}

    @staticmethod
    def paths(count):
        return [f"ReplicatedStorage/Modules/Module{index}.luau" for index in range(count)]

    def owner_of(self, inventory):
        self.editor.return_value = edit_owner.View("ready", edit_owner.PLUGIN, ("session", 1, "snap", 1, inventory))

    def test_a_list_of_any_size_gets_one_answer(self):
        self.owner_of("a" * 32)
        for count in (1, 199, 200, 201, 5000):
            with self.subTest(count=count):
                self.requests.clear()
                asked = self.paths(count)
                result = self.wait(*asked, *asked[:3], timeout=30)  # a path given twice is one file
                parts = [body["paths"] for body in self.sent()]
                self.assertEqual(sum(parts, []), asked)
                self.assertLessEqual(max(map(len, parts)), 200)
                self.assertEqual([body["others"] for body in self.sent()], [False] * (len(parts) - 1) + [True])
                self.assertEqual((result["all_synced"], result["place_in_sync"]), (True, True))
                if count <= 200:
                    self.assertEqual([row["path"] for row in result["files"]], asked)
                else:
                    self.assertEqual((result["count"], result["by_state"], result["files"]), (count, {"in_sync": count}, []))
                    self.assertLess(len(mcp.compact_json(result)), 600)

    def test_a_list_above_the_limit_is_refused_before_any_request(self):
        with mock.patch.object(mcp_bridge, "MAX_WAIT_PATHS", 300), self.assertRaisesRegex(mcp.ToolError, "300 files.*301"):
            self.wait(*self.paths(301))
        self.assertEqual(self.sent(), [])
        self.assertGreaterEqual(mcp_bridge.MAX_WAIT_PATHS, 10_000)

    def test_a_long_answer_names_only_the_files_that_need_attention(self):
        asked = self.paths(401)

        def answer(body):
            files = [item(path, "synced") for path in body["paths"]]
            for row in files:
                if row["path"] == asked[0]:
                    row.update(state="pending", confirmed=False)
                if row["path"] == asked[400]:  # the place holds another text
                    row.update(state="unbased", confirmed=False, studio_sha256="2" * 64)
            return {**reply(*files), **told(), "inventory_id": "a" * 32}

        self.owner_of("a" * 32)
        self.answers = answer
        result = self.wait(*asked, timeout=0)
        self.assertEqual((result["all_synced"], result["place_in_sync"], result["by_state"]),
                         (False, False, {"pending": 1, "in_sync": 399, "unbased": 1}))
        self.assertEqual([(row["path"], row["state"]) for row in result["files"]], [(asked[400], "unbased"), (asked[0], "pending")])

    def test_a_revision_that_moves_in_the_middle_starts_the_comparison_again(self):
        self.owner_of("a" * 32)
        asked = self.paths(201)

        def answer(body):
            answered = self.answer(body)
            changed = self.asked == 1  # after its part was read, a file of it changed and came back in sync
            for row in answered["files"][:1] if body["paths"][0] == asked[0] else ():
                row.update({key: ("1" if changed else "3") * 64 for key in ("local_sha256", "studio_sha256")})
            return {**answered, **told("old" if changed else "new")}

        self.answers = answer
        result = self.wait(*asked, timeout=10, details=True)
        self.assertEqual((result["all_synced"], result["revision"], len(self.sent())), (True, "new", 4))
        self.assertEqual(result["files"][0]["sha256"], "3" * 64, "nothing of the first pass is left")

    def test_a_place_that_others_keep_editing_is_proven_by_two_equal_readings(self):
        self.owner_of("a" * 32)
        self.answers = lambda body: {**self.answer(body), **told(f"r{self.asked}")}
        result = self.wait(*self.paths(201), timeout=10, details=True)
        self.assertEqual((result["all_synced"], len(self.sent()), "revision" in result), (True, 4, False))

    def test_two_inventories_are_never_one_answer(self):
        asked = self.paths(201)
        self.owner_of("b" * 32)

        def moved(body):  # the editor started over between the first part and the second
            return {**self.answer(body), "inventory_id": ("a" if self.asked == 1 else "b") * 32}

        self.answers = moved
        self.assertIs(self.wait(*asked, timeout=10)["all_synced"], True)
        self.assertEqual(len(self.sent()), 4)
        self.answers = lambda body: {**self.answer(body), "inventory_id": ("a" if len(body["paths"]) == 200 else "b") * 32}
        self.requests.clear()
        result = self.wait(*asked, timeout=0)
        self.assertEqual((result["all_synced"], result["by_state"], result["place_in_sync"]), (False, {"pending": 201}, None))
        self.assertEqual((result["files"][0]["detail"], result["files_omitted"]), (mcp.MOVING, 151))
        self.assertLessEqual(len(self.sent()), 6, "a place that never rests ends the call")

    def test_a_part_that_answers_other_paths_proves_nothing(self):
        asked = self.paths(201)
        first = asked[:200]
        self.answers = lambda body: {**self.answer({**body, "paths": first}), "others": {"count": 0, "files": []}}
        self.assertIsNone(mcp_bridge.wait(self.game, "main", asked, timeout=0, grace=0, pauses=mcp.backoff(1.0), calls=mcp.CALLS))

    def test_only_a_part_that_is_behind_is_waited_for(self):
        self.owner_of("a" * 32)
        asked = self.paths(401)

        def answer(body):
            answered = self.answer(body)
            if self.asked == 2:  # the second part has an edit on its way
                answered["files"][0].update(state="pending", confirmed=False)
                answered["done"] = False
            return answered

        self.answers = answer
        self.assertIs(self.wait(*asked, timeout=10)["all_synced"], True)
        self.assertEqual([(body["paths"][0], body["flush"], body["timeout_seconds"] > 0) for body in self.sent()], [
            (asked[0], True, False), (asked[200], True, False), (asked[400], True, False), (asked[200], False, True),
            (asked[0], False, False), (asked[200], False, False), (asked[400], False, False)])

    def test_details_come_in_pages_with_the_syntax_of_each_file(self):
        self.owner_of("a" * 32)
        asked = self.paths(1000)
        broken = {"ok": False, "errors": [{"path": asked[0], "line": 1, "message": "no"}]}
        seen, offset = [], 0
        while offset is not None:
            with mock.patch.object(self.game, "cli", return_value=broken):
                result = self.wait(*asked, timeout=5, details=True, check_syntax=True, offset=offset)
            self.assertLess(len(mcp.compact_json(result)), mcp.MAX_OUTPUT)
            seen += result["files"]
            offset = result.get("next_offset")
        self.assertEqual([row["path"] for row in seen], asked)
        self.assertEqual(seen[0], {"path": asked[0], "state": "in_sync", "sha256": "1" * 64, "class": "ModuleScript",
                                   "parent": "ReplicatedStorage/Modules", "syntax": "error"})
        self.assertEqual((seen[1]["syntax"], result["revision"], result["syntax"]["ok"]), ("ok", "r1", False))
        self.assertNotIn("done", result)


if __name__ == "__main__":
    unittest.main()
