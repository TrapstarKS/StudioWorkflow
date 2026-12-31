"""Which tool calls run side by side in one MCP server. Two disposable games and stand-in tools only."""

import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from studioworkflow import edit_owner, mcp, mcp_lanes

from test_mcp_concurrency import Client, until


def locate(place, studio=False):
    project, _, alias = (place or "").partition("/")
    if project not in ("alpha", "beta"):
        raise mcp.ToolError("Unknown place")
    return project, alias or None, [alias] if alias else ["arena", "main"]


def plan(name, **arguments):
    return mcp_lanes.plan(name, arguments, locate)


class PlanTests(unittest.TestCase):
    def order(self, later, earlier):
        return later.waits_for(earlier)

    def test_reads_wait_for_nothing_and_hold_nothing(self):
        reads = [plan(name, place="alpha/main") for name in sorted(mcp_lanes.READS)]
        reads += [plan("studio", place="alpha/main", action="saved"), plan("rbxl_query", file="p.rbxl"),
                  plan("datastore", place="alpha/main"), plan("bans", place="alpha/main", action="get"),
                  plan("play_test", file="p.rbxl"), plan("play_test", run_id="run-1")]
        for read in reads:
            self.assertEqual((read.after, read.holds, read.barrier), (mcp_lanes.NONE, mcp_lanes.NONE, False))

    def test_writes_follow_each_other_per_place_only(self):
        write = plan("apply", place="alpha/main", path="A.luau")
        for name in sorted(mcp_lanes.PLACE_WRITES | {"undo", "live_luau", "checkpoint", "studio", "disconnect"}):
            with self.subTest(tool=name):
                self.assertTrue(self.order(plan(name, place="alpha/main"), write))
                self.assertTrue(self.order(write, plan(name, place="alpha/main")))
                self.assertFalse(self.order(plan(name, place="alpha/arena"), write))
                self.assertFalse(self.order(plan(name, place="beta/main"), write))
        self.assertTrue(self.order(plan("pause_sync", place="alpha"), write), "without a place it covers them all")

    def test_a_connect_holds_back_no_test_of_a_saved_copy(self):
        connect, saved = plan("connect", place="alpha/main"), plan("play_test", place="alpha/main", source="saved")
        self.assertFalse(self.order(saved, connect))
        self.assertFalse(self.order(plan("seed_assets", place="alpha/main", source="saved"), connect))
        self.assertTrue(self.order(plan("play_test", place="alpha/main"), connect), "a live one needs the editor")
        self.assertTrue(self.order(plan("play_test", place="alpha/main", source="saved", local_scripts=True), connect))
        self.assertTrue(self.order(connect, connect), "the second one answers from the first")
        for name in ("studio", "finish", "change"):
            self.assertTrue(self.order(saved, plan(name, place="alpha/main", save=True)), "it can make a new version")

    def test_one_window_queue_per_game(self):
        read = plan("studio_call", place="alpha/main", tool="get_studio_state")
        edit = plan("studio_call", place="alpha/main", tool="execute_luau")
        self.assertTrue(self.order(read, edit) and self.order(edit, read) and self.order(read, read))
        self.assertTrue(self.order(plan("studio_tools", place="alpha/arena"), edit), "one connection for the project")
        self.assertFalse(self.order(plan("studio_call", place="beta/main", tool="execute_luau"), edit))
        self.assertTrue(self.order(edit, plan("apply", place="alpha/main")))
        self.assertFalse(self.order(read, plan("apply", place="alpha/main")))

    def test_a_sync_wait_holds_back_only_what_would_change_its_answer(self):
        waiting = plan("wait_synced", place="alpha/main")
        for name in ("studio", "disconnect", "live_luau", "checkpoint"):
            self.assertTrue(self.order(plan(name, place="alpha/main"), waiting), name)
        for name in ("apply", "status", "wait_synced", "set_properties"):
            self.assertFalse(self.order(plan(name, place="alpha/main"), waiting), name)

    def test_setup_and_update_stand_alone(self):
        read = plan("status", place="beta/main")
        self.assertTrue(self.order(plan("setup"), read) and self.order(read, plan("setup")))
        update = plan("update", place="alpha/main")
        self.assertFalse(self.order(update, read) or self.order(read, update))
        self.assertTrue(self.order(update, plan("status", place="alpha/main")))
        self.assertTrue(self.order(update, plan("status")), "a read that names no project could be of this one")

    def test_every_tool_that_is_not_a_known_read_keeps_some_order(self):
        for name in mcp.TOOLS:
            with self.subTest(tool=name):
                found = plan(name, place="alpha/main", action="unheard-of")
                known = name in mcp_lanes.READS or name == "rbxl_query"
                self.assertEqual(bool(found.after or found.holds or found.barrier), not known)
        self.assertTrue(self.order(plan("a_new_tool", place="alpha/main"), plan("apply", place="alpha/main")))

    def test_a_call_whose_place_is_unknown_is_lost_and_a_read_is_not(self):
        self.assertIs(plan("apply", place="nowhere/main"), mcp_lanes.LOST)
        self.assertIsNot(plan("status", place="nowhere/main"), mcp_lanes.LOST)
        for params in (None, {"name": ["x"]}, {"name": "apply", "arguments": 3}):
            self.assertIs(mcp.call_plan(object(), {"params": params}), mcp_lanes.LOST)
        self.assertIs(mcp.call_plan(object(), {}), mcp_lanes.LOST)

    def test_a_plan_that_orders_a_call_names_where_it_runs(self):
        self.assertEqual(plan("apply", place="alpha/main").route, ("alpha", "main", frozenset({"main"})))
        self.assertEqual(plan("pause_sync", place="alpha").route, ("alpha", None, frozenset({"arena", "main"})))
        self.assertIsNone(plan("read", place="alpha/main").route)


class LaneTests(unittest.TestCase):
    def test_no_more_than_the_limit_is_live(self):
        lanes = mcp_lanes.Lanes(limit=1)
        first, admitted = lanes.admit(mcp_lanes.Plan()), []
        thread = threading.Thread(target=lambda: admitted.append(lanes.admit(mcp_lanes.Plan())), daemon=True)
        thread.start()
        thread.join(0.05)
        self.assertEqual(admitted, [])
        first.set()
        first.set()  # a second end is harmless
        thread.join(10)
        self.assertEqual(lanes.live, admitted)

    def test_a_cancelled_call_leaves_the_line_without_its_turn(self):
        lanes, gone = mcp_lanes.Lanes(), threading.Event()
        write = mcp_lanes.Plan(after=frozenset("w"), holds=frozenset("w"))
        first, second, third = (lanes.admit(write) for _ in range(3))
        self.assertEqual((first.free, second.free), (True, False))
        turns = []
        threads = [threading.Thread(target=lambda: turns.append(("second", second.turn(gone.is_set))), daemon=True),
                   threading.Thread(target=lambda: turns.append(("third", third.turn(lambda: False))), daemon=True)]
        for thread in threads:
            thread.start()
        gone.set()
        second.wake()
        threads[0].join(10)
        self.assertEqual(turns, [("second", False)])
        second.set()
        threads[1].join(0.05)
        self.assertEqual(turns, [("second", False)], "the third still waits for the first")
        first.set()
        threads[1].join(10)
        self.assertEqual(turns[1:], [("third", True)])


class Stand:
    """A tool body that reports its start and stays inside until released."""

    def __init__(self):
        self.lock = threading.Lock()
        self.started, self.ended, self.gates = [], [], {}
        self.held = set()

    def gate(self, label):
        with self.lock:
            return self.gates.setdefault(label, threading.Event())

    def tool(self, name):
        def body(game, a):
            label = a.get("path") or a.get("code") or a.get("tool") or f"{name}:{game.root.name}"
            with self.lock:
                self.started.append(label)
            while label in self.held and not self.gate(label).wait(0.01):
                if mcp.CALLS.gave_up():
                    break
            with self.lock:
                self.ended.append(label)
            return {"label": label, "game": game.root.name}
        return body

    def release(self, label):
        self.gate(label).set()


class TwoGamesTests(unittest.TestCase):
    TOOLS = ("read_script", "wait_synced", "apply", "studio_call", "live_luau")

    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        projects = {}
        for number, name in enumerate(("alpha", "beta"), 1):
            root = base / name
            root.mkdir()
            identity = f"{number:016x}"
            (root / "studio-workflow.json").write_text(json.dumps({
                "version": 1, "installation_id": identity, "port": 8640 + number,
                "places": {"main": {"place_id": number}, "arena": {"place_id": number + 10}}}), encoding="utf-8")
            projects[name] = {"root": str(root), "installation_id": identity}
        (base / "studio-workflows.json").write_text(json.dumps({"version": 1, "projects": projects}), encoding="utf-8")
        self.calls = self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.stand = Stand()
        self.enterContext(mock.patch.dict(mcp.TOOLS, {
            name: (self.stand.tool(name), *mcp.TOOLS[name][1:]) for name in self.TOOLS}))
        self.base, self.projects = base, projects
        self.catalog = mcp.Catalog(base)
        self.addCleanup(self.catalog.close)
        self.client = Client(self.catalog)
        self.addCleanup(self.finish)

    def finish(self):
        self.stand.held.clear()
        self.client.close()

    def call(self, name, place, **arguments):
        return self.client.request("tools/call", name=name, arguments={"place": place, **arguments})

    def running(self, label):
        until(lambda: label in self.stand.started)

    def waiting(self, request_id):
        """The call is known to the server and has not started."""
        until(lambda: any(call.id == request_id for call in list(self.calls.active)))

    def test_a_long_wait_in_one_game_does_not_delay_a_read_in_another_or_in_its_own(self):
        self.stand.held.add("wait_synced:alpha")
        slow = self.call("wait_synced", "alpha/main")
        self.running("wait_synced:alpha")
        other = self.call("read_script", "beta/main", path="B.luau")
        same = self.call("read_script", "alpha/main", path="A.luau")
        self.assertEqual(self.client.answer(other), {"label": "B.luau", "game": "beta"})
        self.assertEqual(self.client.answer(same), {"label": "A.luau", "game": "alpha"})
        self.assertNotIn(slow, self.client.replies)
        self.stand.release("wait_synced:alpha")
        self.assertEqual(self.client.answer(slow)["game"], "alpha")

    def test_two_writes_to_one_place_keep_their_order_and_another_place_does_not_wait(self):
        self.stand.held.add("first")
        first = self.call("apply", "alpha/main", path="first")
        self.running("first")
        second = self.call("apply", "alpha/main", path="second")
        third = self.call("live_luau", "alpha/main", code="third")
        elsewhere = self.call("apply", "beta/main", path="elsewhere")
        self.assertEqual(self.client.answer(elsewhere)["game"], "beta")
        self.waiting(second), self.waiting(third)
        self.assertEqual(self.stand.started, ["first", "elsewhere"])
        self.stand.release("first")
        for request_id in (first, second, third):
            self.client.answer(request_id)
        self.assertEqual([label for label in self.stand.ended if label != "elsewhere"], ["first", "second", "third"])

    def test_one_studio_call_at_a_time_per_game(self):
        self.stand.held.update(("execute_luau", "get_studio_state"))
        edit = self.call("studio_call", "alpha/main", tool="execute_luau")
        self.running("execute_luau")
        read = self.call("studio_call", "alpha/arena", tool="get_studio_state")
        other = self.call("studio_call", "beta/main", tool="script_read")
        self.assertEqual(self.client.answer(other)["game"], "beta")
        self.waiting(read)
        self.assertNotIn("get_studio_state", self.stand.started)
        self.stand.release("execute_luau")
        self.client.answer(edit)
        self.running("get_studio_state")
        self.stand.release("get_studio_state")
        self.client.answer(read)

    def test_a_cancelled_write_never_starts_and_the_next_one_does(self):
        self.stand.held.add("first")
        first = self.call("apply", "alpha/main", path="first")
        self.running("first")
        doomed = self.call("apply", "alpha/main", path="doomed")
        last = self.call("apply", "alpha/main", path="last")
        self.waiting(doomed), self.waiting(last)
        self.calls.cancel(doomed)
        until(lambda: all(call.id != doomed for call in list(self.calls.active)))
        self.assertEqual(self.stand.started, ["first"])
        self.stand.release("first")
        self.client.answer(first), self.client.answer(last)
        self.assertEqual(self.stand.started, ["first", "last"])
        self.assertNotIn(doomed, self.client.replies)

    def test_cancelling_one_running_call_reaches_only_that_one(self):
        self.stand.held.update(("wait_synced:alpha", "wait_synced:beta"))
        stopped, kept = self.call("wait_synced", "alpha/main"), self.call("wait_synced", "beta/main")
        self.running("wait_synced:alpha"), self.running("wait_synced:beta")
        self.calls.cancel(stopped)
        until(lambda: "wait_synced:alpha" in self.stand.ended)
        self.assertNotIn("wait_synced:beta", self.stand.ended)
        self.stand.release("wait_synced:beta")
        self.assertEqual(self.client.answer(kept)["game"], "beta")
        self.assertNotIn(stopped, self.client.replies)

    def register(self, name, alias):
        root = self.base / name
        root.mkdir()
        (root / "studio-workflow.json").write_text(json.dumps({
            "version": 1, "installation_id": "3" * 16, "port": 8643, "places": {alias: {"place_id": 31}}}),
            encoding="utf-8")
        projects = {**self.projects, name: {"root": str(root), "installation_id": "3" * 16}}
        (self.base / "studio-workflows.json").write_text(json.dumps({"version": 1, "projects": projects}),
                                                         encoding="utf-8")

    def test_calls_sent_during_a_setup_are_routed_after_it(self):
        entered, proceed = threading.Event(), threading.Event()
        self.addCleanup(proceed.set)

        def setup(target, a):
            entered.set()
            proceed.wait(10)
            self.register("gamma", "solo")
            return {"project": "gamma"}

        self.stand.held.add("bare")
        with mock.patch.dict(mcp.TOOLS, {"setup": (setup, *mcp.TOOLS["setup"][1:])}):
            made = self.client.request("tools/call", name="setup", arguments={})
            self.assertTrue(entered.wait(10))
            bare = self.call("apply", "solo", path="bare")
            full = self.call("apply", "gamma/solo", path="full")
            until(lambda: self.client.inbox.qsize() == 2)
            self.assertEqual([call.id for call in list(self.calls.active)], [made], "neither was routed yet")
            proceed.set()
            self.client.answer(made)
            self.running("bare")
            self.waiting(full)
            self.assertEqual(self.stand.started, ["bare"])
            self.stand.release("bare")
            self.assertEqual([self.client.answer(call)["game"] for call in (bare, full)], ["gamma", "gamma"])
        self.assertEqual(self.stand.ended, ["bare", "full"])

    def test_a_write_that_could_not_be_put_in_line_is_refused(self):
        select, failures = self.catalog._select, [OSError("the catalog is being replaced")]

        def flaky(place, *, studio=False):
            if failures:
                raise failures.pop()
            return select(place, studio=studio)

        with mock.patch.object(self.catalog, "_select", side_effect=flaky):
            refused = self.client.reply(self.call("apply", "alpha/main", path="lost"))["result"]
            self.assertTrue(refused["isError"])
            self.assertIn("Nothing was run", refused["content"][0]["text"])
            self.assertEqual(self.stand.started, [])
            self.assertEqual(self.client.answer(self.call("apply", "alpha/main", path="found"))["label"], "found")

    def test_a_write_runs_where_its_line_is_even_if_the_name_moves(self):
        self.stand.held.add("first")
        self.register("gamma", "solo")
        first = self.call("apply", "gamma/solo", path="first")
        self.running("first")
        second = self.call("apply", "solo", path="second")
        self.waiting(second)
        with mock.patch.object(self.catalog, "_select", return_value=("beta", "main")):
            self.stand.release("first")
            self.assertEqual(self.client.answer(second)["game"], "gamma")
        self.client.answer(first)

    def test_a_project_whose_places_changed_in_line_is_refused(self):
        plan = mcp_lanes.Plan(route=("alpha", None, frozenset({"main"})))
        with mock.patch.object(self.calls, "plan", return_value=plan), \
                self.assertRaisesRegex(mcp.ToolError, "Nothing was run"):
            mcp.planned_route(self.catalog, "alpha", False)

    def test_a_closed_client_still_gets_the_calls_it_sent(self):
        self.stand.held.add("first")
        sent = [self.call("apply", "alpha/main", path=path) for path in ("first", "second")]
        self.running("first")
        self.client.inbox.put(None)
        self.client.loop.join(0.05)
        self.assertTrue(self.client.loop.is_alive())
        self.stand.release("first")
        self.client.loop.join(10)
        self.assertFalse(self.client.loop.is_alive())
        self.assertEqual(self.client.order, sent)

    def test_a_tool_that_fails_frees_its_place_in_line(self):
        def broken(game, a):
            raise RuntimeError("fixture")

        with mock.patch.dict(mcp.TOOLS, {"apply": (broken, *mcp.TOOLS["apply"][1:])}):
            failed = self.client.reply(self.call("apply", "alpha/main", path="A.luau"))
        self.assertTrue(failed["result"]["isError"])
        self.assertEqual(self.client.answer(self.call("live_luau", "alpha/main", code="next"))["label"], "next")


class SharedStateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def console(self, slow_next):
        """A console whose calls at level=slow stay inside until the returned function lets them go."""
        entered, proceed = threading.Event(), threading.Event()
        self.addCleanup(proceed.set)
        self.enterContext(mock.patch.dict(mcp.CONSOLE_CURSORS, clear=True))

        class Console:
            root = self.root
            asked = []

            def place(self, name):
                return name

            def cli(self, *arguments):
                self.asked.append(arguments[arguments.index("--since") + 1] if "--since" in arguments else None)
                if "slow" in arguments:
                    entered.set()
                    proceed.wait(10)
                    return {"next": slow_next}
                return {"next": self.following}

        game = Console()

        def read(following):
            game.following = following
            mcp.tool_console(game, {"place": "main"})

        def start():
            thread = threading.Thread(target=mcp.tool_console, args=(game, {"place": "main", "level": "slow"}))
            thread.start()
            self.assertTrue(entered.wait(10))

            def finish():
                proceed.set()
                thread.join(10)
            return finish
        return game, read, start

    def cursor(self):
        return [cursor for _, cursor in mcp.CONSOLE_CURSORS.values()]

    def test_a_slower_console_read_does_not_move_the_cursor_back(self):
        _, read, start = self.console(slow_next=5)
        finish = start()
        read(9)
        finish()
        self.assertEqual(self.cursor(), [9])

    def test_a_console_read_from_before_the_index_started_over_is_forgotten(self):
        game, read, start = self.console(slow_next=105)
        read(100)
        finish = start()
        read(2)  # the index started over
        self.assertEqual(self.cursor(), [2])
        finish()
        self.assertEqual(self.cursor(), [2])
        read(4)
        self.assertEqual(self.cursor(), [4])
        self.assertEqual(game.asked, [None, 100, 100, 2], "no line after the restart was skipped")

    def test_two_calls_start_one_bridge(self):
        game = mcp.Game.__new__(mcp.Game)
        game.root = game.state = self.root
        started, both = [], threading.Barrier(2)
        game.bridge_alive = lambda: bool(started)
        results = []

        def ensure():
            both.wait(10)
            results.append(game.ensure_bridge())

        with mock.patch.object(mcp, "spawn", side_effect=lambda command, log: started.append(command)):
            threads = [threading.Thread(target=ensure) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        self.assertEqual((len(started), sorted(results)), (1, [False, True]))

    def test_a_probe_of_one_call_is_never_read_as_an_owner_by_another(self):
        game = mcp.Game.__new__(mcp.Game)
        game.root = game.state = self.root
        probing, proceed, seen = threading.Event(), threading.Event(), []

        def locked(*_):
            probing.set()
            proceed.wait(10)
            return False

        def operation(*_):
            seen.append(proceed.is_set())
            return mock.MagicMock()

        def work():
            with mcp.studio_operation(game, "main", "connect"):
                pass

        with mock.patch.object(mcp.change, "locked", side_effect=locked), \
                mock.patch.object(mcp.studio_lifecycle, "operation", side_effect=operation):
            probe = threading.Thread(target=mcp.owned_by_change, args=(game, "main", "A.luau"))
            probe.start()
            self.assertTrue(probing.wait(10))
            worker = threading.Thread(target=work)
            worker.start()
            worker.join(0.05)
            self.assertEqual(seen, [])
            proceed.set()
            probe.join(10), worker.join(10)
        self.assertEqual(seen, [True])
        self.assertTrue(edit_owner.PROBE.acquire(blocking=False), "left free")
        edit_owner.PROBE.release()


if __name__ == "__main__":
    unittest.main()
