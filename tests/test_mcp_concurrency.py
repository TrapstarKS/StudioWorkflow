"""Five independent Plays in one MCP server. Disposable folders and a mocked Play host only."""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studioworkflow import mcp, packages, playtest, studio, tool_texts


def until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        time.sleep(0.01)


class Stage:
    """Stands in for the Play host. A run stays inside play_test until the test releases its seconds."""

    def __init__(self):
        self.lock = threading.Lock()
        self.gates = {}
        self.failures = {}
        self.results = {}
        self.requests = []
        self.entered = threading.Semaphore(0)

    def gate(self, label):
        with self.lock:
            return self.gates.setdefault(label, threading.Event())

    def release(self, *labels):
        for label in labels:
            self.gate(label).set()

    def __call__(self, request, job=None):
        label = request["seconds"]
        with self.lock:
            self.requests.append(dict(request))
        self.entered.release()
        gate = self.gate(label)
        while not gate.wait(0.01):
            if job is not None and job.cancelled:
                raise playtest.Cancelled("play_test was cancelled")
        if label in self.failures:
            raise self.failures[label]
        return self.results.get(label, {"ok": True, "label": label})


class Client:
    """Feeds the request loop as the stdin reader does and collects the replies it writes."""

    def __init__(self, game):
        self.inbox = queue.Queue()
        self.replies = {}
        self.order = []
        self.changed = threading.Condition()
        self.sent = 0
        self.loop = threading.Thread(target=mcp.answer_requests, args=(game, self.inbox, self.write), daemon=True)
        self.loop.start()

    def write(self, reply):
        with self.changed:
            self.replies[reply["id"]] = reply
            self.order.append(reply["id"])
            self.changed.notify_all()

    def request(self, method, **params):
        self.sent += 1
        self.inbox.put({"jsonrpc": "2.0", "id": self.sent, "method": method, "params": params})
        return self.sent

    def play(self, **arguments):
        return self.request("tools/call", name="play_test", arguments=arguments)

    def reply(self, request_id, seconds=10):
        with self.changed:
            if not self.changed.wait_for(lambda: request_id in self.replies, seconds):
                raise AssertionError(f"no reply to request {request_id}")
            return self.replies[request_id]

    def answer(self, request_id):
        result = self.reply(request_id)["result"]
        text = result["content"][0]["text"]
        if result.get("isError"):
            raise mcp.ToolError(text)
        return json.loads(text)

    def close(self):
        self.inbox.put(None)
        self.loop.join(10)


class PlayCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "p.rbxl").write_bytes(b"fixture")
        self.game = SimpleNamespace(root=self.root, state=self.root / ".studio-workflow")
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.dict(mcp.PLAY_STARTING, clear=True))
        self.enterContext(mock.patch.object(mcp, "PLAY_TOPICS", set()))
        self.calls = self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=self.root / "absent"))
        self.enterContext(mock.patch.object(playtest, "resolve_user_id", side_effect=AssertionError("no lookup")))
        self.stage = Stage()
        self.enterContext(mock.patch.object(playtest, "play_test", self.stage))
        self.addCleanup(self.settle)

    def settle(self):
        mcp.cancel_plays()
        deadline = time.monotonic() + 10
        while self.calls.active and time.monotonic() < deadline:
            time.sleep(0.01)

    def client(self):
        client = Client(self.game)
        self.addCleanup(client.close)
        return client

    def play(self, **arguments):
        return mcp.tool_play_test(self.game, arguments)

    def launch(self, seconds, **arguments):
        reply = self.play(file="p.rbxl", seconds=seconds, wait=0, **arguments)
        self.assertTrue(reply["running"])
        return reply["run_id"]

    def launch_five(self):
        runs = {seconds: self.launch(seconds) for seconds in range(1, 6)}
        for _ in runs:
            self.assertTrue(self.stage.entered.acquire(timeout=10), "the five are inside Play together")
        return runs


class IndependentPlayTests(PlayCase):
    def test_five_runs_of_one_workspace_play_at_once_under_their_own_ids(self):
        self.assertGreaterEqual(mcp.MAX_PROJECT_PLAYS, 5)
        with mock.patch.object(mcp, "MAX_PROJECT_PLAYS", 5):
            runs = self.launch_five()
            self.assertEqual(len(set(runs.values())), 5)
            for run_id in runs.values():
                self.assertRegex(run_id, r"^run-[0-9a-f]{24}$")
            with mock.patch.object(mcp, "start_kiu_play") as start, \
                    self.assertRaisesRegex(mcp.ToolError, "Too many pending play tests"):
                self.play(file="p.rbxl", seconds=6, wait=0)
            start.assert_not_called()
            self.stage.release(3)
            self.assertEqual(self.play(run_id=runs[3], wait=10), {"ok": True, "label": 3})
            for seconds in (1, 2, 4, 5):
                self.assertTrue(self.play(run_id=runs[seconds], wait=0)["running"])
            runs[6] = self.launch(6)
            self.stage.release(1, 2, 4, 5, 6)
            for seconds in (6, 5, 1, 4, 2):
                self.assertEqual(self.play(run_id=runs[seconds], wait=10), {"ok": True, "label": seconds})
        self.assertFalse(mcp.PLAYS)
        self.assertFalse(mcp.PLAY_STARTING)

    def test_racing_launches_never_exceed_the_limit(self):
        racers = mcp.MAX_PROJECT_PLAYS + 3
        ready, outcomes = threading.Barrier(racers), []

        def race(seconds):
            ready.wait(10)
            try:
                outcomes.append(self.play(file="p.rbxl", seconds=seconds, wait=0)["run_id"])
            except mcp.ToolError as error:
                outcomes.append(error)

        threads = [threading.Thread(target=race, args=(seconds,)) for seconds in range(1, racers + 1)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15)
        started = [outcome for outcome in outcomes if isinstance(outcome, str)]
        refused = [outcome for outcome in outcomes if isinstance(outcome, mcp.ToolError)]
        self.assertEqual((len(started), len(set(started)), len(refused)), (mcp.MAX_PROJECT_PLAYS,) * 2 + (3,))
        self.assertTrue(all("Too many pending play tests" in str(error) for error in refused))
        self.assertEqual(set(mcp.PLAYS), set(started))
        self.assertFalse(mcp.PLAY_STARTING)

    def test_unread_reports_hold_no_slot_and_only_the_newest_are_kept(self):
        with mock.patch.object(mcp, "MAX_PROJECT_PLAYS", 1), mock.patch.object(mcp, "MAX_PROJECT_REPORTS", 2):
            runs = []
            for seconds in (1, 2, 3):
                runs.append(self.launch(seconds))
                with self.assertRaisesRegex(mcp.ToolError, "Too many"):
                    self.play(file="p.rbxl", seconds=9, wait=0)
                self.stage.release(seconds)
                self.assertTrue(mcp.PLAYS[runs[-1]].wait(10), "finished, and nobody read it")
            runs.append(self.launch(4))
            self.assertEqual(list(mcp.PLAYS), runs[1:], "the oldest unread report made room")
            with self.assertRaisesRegex(mcp.ToolError, "No play test"):
                self.play(run_id=runs[0])
            self.assertEqual(self.play(run_id=runs[2])["label"], 3)
            self.assertEqual(self.play(run_id=runs[1])["label"], 2)
            self.assertFalse(mcp.PLAYS[runs[3]].cancelled)

    def test_last_never_picks_among_several_pending_runs(self):
        first, second = self.launch(1), self.launch(2)
        for action in ({}, {"cancel": True}, {"report_offset": 0}):
            with self.subTest(action=action), self.assertRaisesRegex(mcp.ToolError, "exact run_id") as refused:
                self.play(run_id="last", wait=0, **action)
            self.assertNotIn(first, str(refused.exception))
            self.assertNotIn(second, str(refused.exception))
        self.assertFalse(mcp.PLAYS[first].cancelled or mcp.PLAYS[second].cancelled)
        self.stage.release(1)
        self.assertEqual(self.play(run_id=first, wait=10)["label"], 1)
        self.assertEqual(self.play(run_id="last", wait=0)["run_id"], second, "one run left: last is unambiguous")
        self.assertTrue(self.play(run_id="last", cancel=True)["cancelled"])
        self.assertFalse(mcp.PLAYS)

    def test_cancelling_one_run_leaves_the_other_four_playing(self):
        runs = self.launch_five()
        for guess in ("run-" + "0" * 24, runs[2][:-1], runs[2].upper(), ""):
            with self.subTest(guess=guess), self.assertRaises(mcp.ToolError):
                self.play(run_id=guess, cancel=True, wait=0)
        self.assertFalse(any(job.cancelled for job in mcp.PLAYS.values()))
        reply = self.play(run_id=runs[2], cancel=True)
        self.assertEqual((reply["cancelled"], reply["run_id"]), (True, runs[2]))
        self.assertEqual(set(mcp.PLAYS), set(runs.values()) - {runs[2]})
        self.assertFalse(any(job.cancelled or job.done.is_set() for job in mcp.PLAYS.values()))
        with self.assertRaisesRegex(mcp.ToolError, "No play test"):
            self.play(run_id=runs[2], cancel=True)
        self.stage.release(1, 3, 4, 5)
        for seconds in (1, 3, 4, 5):
            self.assertEqual(self.play(run_id=runs[seconds], wait=10)["label"], seconds)

    def test_a_failed_run_reaches_its_own_caller_and_nobody_else(self):
        self.stage.failures[2] = RuntimeError("play_test failed: boom")
        runs = {seconds: self.launch(seconds) for seconds in (1, 2, 3)}
        self.stage.release(2)
        with self.assertRaisesRegex(mcp.ToolError, "play_test failed: boom"):
            self.play(run_id=runs[2], wait=10)
        self.assertEqual(set(mcp.PLAYS), {runs[1], runs[3]})
        for seconds in (1, 3):
            self.assertTrue(self.play(run_id=runs[seconds], wait=0)["running"])
        runs[4] = self.launch(4)
        self.stage.release(1, 3, 4)
        for seconds in (4, 1, 3):
            self.assertEqual(self.play(run_id=runs[seconds], wait=10), {"ok": True, "label": seconds})

    def test_several_readers_of_one_run_cannot_all_take_its_report(self):
        run_id, outcomes = self.launch(1), []

        def read():
            try:
                outcomes.append(self.play(run_id=run_id, wait=10))
            except mcp.ToolError as error:
                outcomes.append(str(error))

        readers = [threading.Thread(target=read) for _ in range(4)]
        for reader in readers:
            reader.start()
        self.stage.release(1)
        for reader in readers:
            reader.join(15)
        self.assertEqual([outcome for outcome in outcomes if isinstance(outcome, dict)], [{"ok": True, "label": 1}])
        gone = [outcome for outcome in outcomes if isinstance(outcome, str)]
        self.assertEqual(len(gone), 3)
        self.assertTrue(all(text.startswith(f"No play test {run_id}") for text in gone))
        self.assertFalse(mcp.PLAYS)

    def test_a_paged_report_is_read_by_its_id_while_other_runs_play(self):
        big = {"ok": True, "output": ["line " * 40] * 500}
        self.stage.results[1] = big
        first, second = self.launch(1), self.launch(2)
        self.stage.release(1)
        cursor = self.play(run_id=first, wait=10)
        self.assertEqual((cursor["truncated"], cursor["run_id"], cursor["next_offset"]), (True, first, 0))
        with self.assertRaisesRegex(mcp.ToolError, "exact run_id"):
            self.play(run_id="last", report_offset=0)
        with self.assertRaisesRegex(mcp.ToolError, "report_offset must be less"):
            self.play(run_id=first, report_offset=cursor["total_chars"])
        pieces, offset = [], 0
        while offset is not None:
            self.assertTrue(self.play(run_id=second, wait=0)["running"], "the other run is polled between pages")
            page = self.play(run_id=first, report_offset=offset)
            pieces.append(page["report_json"])
            offset = page["next_offset"]
        self.assertGreater(len(pieces), 1)
        self.assertEqual(json.loads("".join(pieces)), big)
        self.assertEqual(list(mcp.PLAYS), [second])
        with self.assertRaisesRegex(mcp.ToolError, "No play test"):
            self.play(run_id=first, report_offset=0)
        self.stage.release(2)
        self.assertEqual(self.play(run_id=second, wait=10)["label"], 2)


class RequestLoopTests(PlayCase):
    def test_other_requests_are_answered_while_play_calls_wait(self):
        client = self.client()
        first = client.play(file="p.rbxl", seconds=1, wait=30)
        self.assertTrue(self.stage.entered.acquire(timeout=10))
        ping = client.request("ping")
        self.assertEqual(client.reply(ping)["result"], {})
        second = client.play(file="p.rbxl", seconds=2, wait=30)
        listing = client.request("tools/list")
        self.assertIn("tools", client.reply(listing)["result"])
        self.assertEqual(client.order, [ping, listing], "both Plays are still waited for")
        self.stage.release(2)
        self.assertEqual(client.answer(second), {"ok": True, "label": 2})
        self.assertNotIn(first, client.replies)
        self.stage.release(1)
        self.assertEqual(client.answer(first), {"ok": True, "label": 1})
        self.assertEqual(client.order, [ping, listing, second, first])
        self.assertFalse(mcp.PLAYS)

    def test_five_calls_wait_together_and_each_gets_its_own_report(self):
        client = self.client()
        calls = {seconds: client.play(file="p.rbxl", seconds=seconds, wait=30) for seconds in range(1, 6)}
        for _ in calls:
            self.assertTrue(self.stage.entered.acquire(timeout=10))
        until(lambda: self.calls.waiting == 5)
        status = client.request("ping")
        self.assertEqual(client.reply(status)["result"], {})
        for seconds in (5, 3, 1, 4, 2):
            self.stage.release(seconds)
            self.assertEqual(client.answer(calls[seconds]), {"ok": True, "label": seconds})
        self.assertEqual(client.order, [status] + [calls[seconds] for seconds in (5, 3, 1, 4, 2)])
        until(lambda: not self.calls.active)
        self.assertEqual(self.calls.waiting, 0)
        self.assertFalse(mcp.PLAYS)

    def test_a_poll_of_one_run_waits_while_another_is_started_read_and_cancelled(self):
        client = self.client()
        slow = client.answer(client.play(file="p.rbxl", seconds=1, wait=0))["run_id"]
        waiting = client.play(run_id=slow, wait=30)
        until(lambda: self.calls.waiting == 1)
        quick = client.answer(client.play(file="p.rbxl", seconds=2, wait=0))["run_id"]
        self.assertTrue(client.answer(client.play(run_id=quick, wait=0))["running"])
        self.stage.release(2)
        self.assertEqual(client.answer(client.play(run_id=quick, wait=10)), {"ok": True, "label": 2})
        doomed = client.answer(client.play(file="p.rbxl", seconds=3, wait=0))["run_id"]
        self.assertTrue(client.answer(client.play(run_id=doomed, cancel=True))["cancelled"])
        self.assertNotIn(waiting, client.replies)
        self.assertFalse(mcp.PLAYS[slow].cancelled)
        self.stage.release(1)
        self.assertEqual(client.answer(waiting), {"ok": True, "label": 1})

    def test_a_cancelled_poll_keeps_the_run_and_a_cancelled_launch_ends_its_own(self):
        client = self.client()
        run_id = client.answer(client.play(file="p.rbxl", seconds=1, wait=0))["run_id"]
        poll = client.play(run_id=run_id, wait=30)
        until(lambda: self.calls.waiting == 1)
        self.calls.cancel(poll)  # what the stdin reader does with notifications/cancelled
        until(lambda: not self.calls.active)
        launch = client.play(file="p.rbxl", seconds=2, wait=30)
        until(lambda: self.calls.waiting == 1)
        abandoned = next(job for key, job in mcp.PLAYS.items() if key != run_id)
        self.calls.cancel(launch)
        self.assertTrue(abandoned.wait(10), "nobody has its run_id, so it is ended")
        until(lambda: not self.calls.active)
        self.assertTrue(abandoned.abandoned)
        kept = mcp.PLAYS[run_id]
        self.assertFalse(kept.cancelled or kept.done.is_set())
        self.stage.release(1)
        self.assertEqual(client.answer(client.play(run_id=run_id, wait=10)), {"ok": True, "label": 1})
        self.assertFalse(client.replies.keys() & {poll, launch}, "a cancelled call's answer is not written")
        with self.assertRaisesRegex(mcp.ToolError, "No play test last"):
            client.answer(client.play(run_id="last", wait=0))

    def test_beyond_the_waiting_limit_a_call_answers_running_at_once(self):
        client = self.client()
        with mock.patch.object(mcp, "MAX_WAITING_CALLS", 1):
            first = client.play(file="p.rbxl", seconds=1, wait=30)
            until(lambda: self.calls.waiting == 1)
            second = client.answer(client.play(file="p.rbxl", seconds=2, wait=30))
            self.assertTrue(second["running"])
            self.assertNotIn(first, client.replies)
            self.stage.release(1, 2)
            self.assertEqual(client.answer(first)["label"], 1)
            self.assertEqual(client.answer(client.play(run_id=second["run_id"], wait=10))["label"], 2)

    def test_a_play_call_that_does_not_wait_keeps_its_place_in_line(self):
        client = self.client()
        refused = client.play(file="missing.rbxl")
        ping = client.request("ping")
        started = client.play(file="p.rbxl", seconds=1, wait=0)
        after = client.request("ping")
        client.reply(after)
        self.assertEqual(client.order, [refused, ping, started, after])
        self.assertTrue(client.reply(refused)["result"]["isError"])
        self.assertTrue(client.answer(started)["running"])

    def test_the_server_writes_whole_replies_in_order_around_play_calls(self):
        lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                  "params": {"name": "play_test", "arguments": {"file": "p.rbxl", "wait": 0}}},
                 {"jsonrpc": "2.0", "id": 3, "method": "ping"},
                 {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                  "params": {"name": "play_test", "arguments": {"run_id": "run-unknown", "wait": 30}}},
                 {"jsonrpc": "2.0", "id": 5, "method": "ping"}]
        environment = {key: value for key, value in os.environ.items()
                       if key not in ("STUDIOWORKFLOW_ROOT", "CLAUDE_PROJECT_DIR")}
        environment["STUDIOWORKFLOW_WORKSPACE_MEMORY"] = str(self.root / "memory.json")
        empty = self.root / "empty"
        empty.mkdir()
        done = subprocess.run([sys.executable, "-m", "studioworkflow.mcp", "--root", str(empty)],
                              input="".join(json.dumps(line) + "\n" for line in lines), capture_output=True,
                              text=True, encoding="utf-8", timeout=120, env=environment,
                              cwd=Path(mcp.__file__).resolve().parent.parent,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(done.returncode, 0, done.stderr)
        replies = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3, 4, 5])
        self.assertIn("studio-workflow.json", replies[1]["result"]["content"][0]["text"])
        self.assertIn("No play test run-unknown", replies[3]["result"]["content"][0]["text"])
        self.assertTrue(replies[1]["result"]["isError"] and replies[3]["result"]["isError"])


class CallTrackingTests(unittest.TestCase):
    def test_a_cancellation_reaches_only_the_call_it_names(self):
        calls, stopped, seen = mcp.Calls(), [], {}
        ready, proceed = threading.Barrier(3), threading.Event()

        def call(request_id):
            calls.begin(request_id)
            calls.on_give_up(lambda: stopped.append(request_id))
            ready.wait(10)
            proceed.wait(10)
            seen[request_id] = (calls.gave_up(), calls.end())

        threads = [threading.Thread(target=call, args=(request_id,)) for request_id in (1, 2)]
        for thread in threads:
            thread.start()
        ready.wait(10)
        calls.cancel(2)
        self.assertFalse(calls.gave_up(), "this thread answers no request")
        proceed.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual(stopped, [2])
        self.assertEqual(seen, {1: (False, True), 2: (True, False)})
        self.assertEqual((calls.active, calls.abandoned), ([], set()))
        self.assertTrue(calls.begin(2), "the cancellation was spent on the call it named")
        self.assertTrue(calls.end())

    def test_a_waiting_call_returns_its_turn_and_the_waiters_are_capped(self):
        calls = mcp.Calls()
        self.assertTrue(calls.yield_turn(), "outside the request loop the caller simply waits")
        calls.begin(1)
        self.assertTrue(calls.yield_turn(), "answered in line: there is no turn to give back")
        self.assertEqual(calls.waiting, 0)
        calls.end()
        with mock.patch.object(mcp, "MAX_WAITING_CALLS", 1):
            first, second, outcome = threading.Event(), threading.Event(), []
            calls.begin(2, first)
            self.assertFalse(first.is_set())
            self.assertTrue(calls.yield_turn())
            self.assertTrue(calls.yield_turn(), "asking twice counts once")
            self.assertEqual((first.is_set(), calls.waiting), (True, 1))

            def other():
                calls.begin(3, second)
                outcome.append(calls.yield_turn())
                outcome.append(calls.end())

            thread = threading.Thread(target=other)
            thread.start()
            thread.join(10)
            self.assertEqual((outcome, second.is_set()), ([False, True], False))
            self.assertTrue(calls.end())
        self.assertEqual((calls.waiting, calls.active), (0, []))


class AssetAndPlayerTests(PlayCase):
    def run_now(self, **arguments):
        self.stage.release(arguments.setdefault("seconds", 1))
        return self.play(file="p.rbxl", wait=10, **arguments)

    def test_asset_auth_reaches_the_host_only_when_asked(self):
        self.assertEqual(self.run_now(), {"ok": True, "label": 1})
        self.assertEqual(self.run_now(seconds=2, asset_auth="studio", user="-2"), {"ok": True, "label": 2})
        plain, authorized = self.stage.requests
        self.assertNotIn("asset_auth", plain)
        self.assertIsNone(plain["user"])
        self.assertEqual((authorized["asset_auth"], authorized["user"]), ("studio", "-2"))
        self.assertFalse({"profile_dir", "seed", "capture_dir"} & authorized.keys())
        self.assertIs(authorized["allow_http"], False)

    def test_asset_auth_is_refused_before_any_access(self):
        game = mock.Mock(root=self.root, state=self.root / ".studio-workflow")
        with mock.patch.object(mcp, "play_place") as place, mock.patch.object(mcp, "start_play") as start:
            for value in (None, 0, True, "", "Studio", "studio ", ["studio"]):
                with self.subTest(asset_auth=value), self.assertRaisesRegex(mcp.ToolError, 'must be "studio"'):
                    mcp.tool_play_test(game, {"file": "p.rbxl", "asset_auth": value})
            for fields in ({"allow_http": True}, {"seed": [{"store": "s", "key": "k"}]},
                           {"seed_from_real": True, "profile": "main", "user": "1"}):
                with self.subTest(fields=fields), self.assertRaisesRegex(mcp.ToolError, "without seeds or game HTTP"):
                    mcp.tool_play_test(game, {"file": "p.rbxl", "asset_auth": "studio", **fields})
            with self.assertRaisesRegex(mcp.ToolError, "exactly file, replication and steps"):
                mcp.tool_play_test(game, {"file": "p.rbxl", "asset_auth": "studio", "steps": [{"wait": 0}],
                                          "replication": {"mode": "isolated", "clients": 1}})
            for poll in ({"run_id": "run-unknown"}, {"run_id": "last", "cancel": True}):
                with self.subTest(poll=poll), self.assertRaisesRegex(mcp.ToolError, "only available when starting"):
                    mcp.tool_play_test(game, {**poll, "asset_auth": "studio"})
            place.assert_not_called()
            start.assert_not_called()
        self.assertEqual(game.mock_calls, [])
        self.assertFalse(mcp.PLAYS)
        self.assertFalse(self.stage.requests)

    def test_a_capture_takes_a_simulated_user_and_still_refuses_real_access(self):
        capture = {"steps": [{"capture": True}]}
        self.assertTrue(self.run_now(user="-2", asset_auth="studio", **capture)["ok"])
        sent, = self.stage.requests
        self.assertEqual((sent["user"], sent["asset_auth"]), ("-2", "studio"))
        self.assertEqual(Path(sent["capture_dir"]).parent, self.game.state / "captures")
        self.assertFalse({"profile_dir", "seed"} & sent.keys())
        with mock.patch.object(mcp, "play_place") as place:
            for fields in ({"players": 2}, {"players": ["-2", "-3"]}, {"profile": "main"}, {"allow_http": True},
                           {"seed": [{"store": "s", "key": "k"}]},
                           {"user": "1", "profile": "main", "seed_from_real": True}):
                with self.subTest(fields=fields), self.assertRaisesRegex(mcp.ToolError, "captures require"):
                    self.play(file="p.rbxl", **capture, **fields)
            place.assert_not_called()
        self.assertEqual(len(self.stage.requests), 1)

    def test_a_script_list_plays_only_the_listed_files(self):
        files = self.root / "studio" / "demo" / "Files"
        (files / "ServerScriptService").mkdir(parents=True)
        self.game.place = lambda name=None: "demo"
        listed = ["ServerScriptService/Main.server.luau"]

        def start(scripts):
            return mcp.start_kiu_play(self.game, {"file": "p.rbxl", "place": "demo", "local_scripts": scripts})

        with mock.patch.object(mcp, "start_play") as started:
            for scripts, paths in ((True, None), (listed, listed)):
                start(scripts)
                sent = started.call_args.args[0]
                self.assertEqual((sent["local_scripts"], sent.get("local_script_paths")), (str(files), paths))
            for scripts in ("yes", 1, None, {}, [], ["../Main.server.luau"], ["Main.txt"], [1]):
                with self.subTest(local_scripts=scripts), self.assertRaisesRegex(mcp.ToolError, "local_scripts"):
                    start(scripts)
            start(False)
            self.assertNotIn("local_scripts", started.call_args.args[0])
            self.assertEqual(started.call_count, 3)

    def test_the_tool_describes_the_new_fields_and_limits(self):
        play = next(tool for tool in mcp.describe() if tool["name"] == "play_test")
        fields = play["inputSchema"]["properties"]
        self.assertEqual(fields["asset_auth"]["enum"], ["studio"])
        self.assertNotIn("default", fields["asset_auth"])
        self.assertNotIn("required", play["inputSchema"])
        self.assertNotIn("asset_auth", play["inputSchema"]["then"]["properties"])
        self.assertIn(f"Up to {mcp.MAX_PROJECT_PLAYS} runs play at once", tool_texts.TEXTS["play_test"])
        self.assertIn("refused while several are pending", fields["run_id"]["description"])


class SavedCopyTests(PlayCase):
    def setUp(self):
        for table in (mcp.SAVED_DOWNLOADS, mcp.SAVED_OURS, mcp.SAVED_HELD):
            self.enterContext(mock.patch.dict(table, clear=True))
        super().setUp()
        self.game = SimpleNamespace(root=self.root, state=self.root / ".studio-workflow",
                                    config={"places": {"demo": {"place_id": 1}}}, place=lambda name=None: "demo",
                                    cli=mock.Mock(return_value={"latest_version": 7}))
        self.folder = self.game.state / "play"
        self.enterContext(mock.patch.object(packages, "read_key", return_value="fixture"))

    def names(self):
        return sorted(path.name for path in self.folder.iterdir())

    def versions(self):
        """Each version downloads as its own small binary place."""
        return mock.patch.object(studio, "download_place",
                                 side_effect=lambda key, place_id, version: b"<roblox!%d" % version)

    def saved_run(self, version, seconds):
        self.game.cli.return_value = {"latest_version": version}
        self.stage.release(seconds)
        return self.play(source="saved", seconds=seconds, wait=10)["label"]

    def test_five_saved_runs_fetch_one_version_once(self):
        entered, proceed = threading.Event(), threading.Event()

        def download(key, place_id, version):
            entered.set()
            proceed.wait(10)
            return b"<roblox!fixture"

        with mock.patch.object(studio, "download_place", side_effect=download) as fetched:
            runs = [self.play(source="saved", seconds=seconds, wait=0)["run_id"] for seconds in range(1, 6)]
            self.assertTrue(entered.wait(10))
            self.stage.release(1, 2, 3, 4, 5)
            proceed.set()
            labels = [self.play(run_id=run_id, wait=10)["label"] for run_id in runs]
        self.assertEqual(labels, [1, 2, 3, 4, 5])
        fetched.assert_called_once_with("fixture", 1, 7)
        self.assertEqual({request["file"] for request in self.stage.requests},
                         {str(self.folder / "demo-saved-v7.rbxl")})
        self.assertEqual(self.names(), ["demo-saved-v7.rbxl"])
        self.assertFalse(mcp.SAVED_DOWNLOADS)

    def test_a_cancelled_run_waiting_for_a_download_does_not_fetch_or_block_the_rest(self):
        entered, proceed = threading.Event(), threading.Event()

        def download(key, place_id, version):
            entered.set()
            proceed.wait(10)
            return b"<roblox!fixture"

        with mock.patch.object(studio, "download_place", side_effect=download) as fetched:
            first = self.play(source="saved", seconds=1, wait=0)["run_id"]
            self.assertTrue(entered.wait(10))
            second = self.play(source="saved", seconds=2, wait=0)["run_id"]
            third = self.play(source="saved", seconds=3, wait=0)["run_id"]
            self.assertTrue(self.play(run_id=second, cancel=True, wait=10)["cancelled"])
            self.stage.release(1, 3)
            proceed.set()
            self.assertEqual(self.play(run_id=first, wait=10)["label"], 1)
            self.assertEqual(self.play(run_id=third, wait=10)["label"], 3)
        fetched.assert_called_once()
        self.assertEqual(self.names(), ["demo-saved-v7.rbxl"])

    def test_an_older_saved_copy_stays_while_a_run_or_another_server_may_use_it(self):
        self.folder.mkdir(parents=True)
        foreign = self.folder / "demo-saved-v1.rbxl"
        foreign.write_bytes(b"<roblox!one")
        self.game.cli.return_value = {"latest_version": 1}
        with self.versions():
            playing = self.play(source="saved", seconds=1, wait=0)["run_id"]
            self.assertTrue(self.stage.entered.acquire(timeout=10))
            self.assertEqual(self.saved_run(2, 2), 2)
            self.assertEqual(self.names(), ["demo-saved-v1.rbxl", "demo-saved-v2.rbxl"], "v1 is still playing")
            self.stage.release(1)
            self.assertEqual(self.play(run_id=playing, wait=10)["label"], 1)
            self.assertEqual(self.saved_run(3, 3), 3)
            self.assertEqual(self.names(), ["demo-saved-v1.rbxl", "demo-saved-v3.rbxl"],
                             "this server's v2 went. The recent v1 may be another server's")
            long_ago = time.time() - mcp.SAVED_GRACE_SECONDS - 60
            os.utime(foreign, (long_ago, long_ago))
            self.assertEqual(self.saved_run(4, 4), 4)
            self.assertEqual(self.names(), ["demo-saved-v4.rbxl"])
            recently = time.time() - 30  # another server played this server's own download since
            os.utime(self.folder / "demo-saved-v4.rbxl", (recently, recently))
            self.assertEqual(self.saved_run(5, 5), 5)
            self.assertEqual(self.names(), ["demo-saved-v4.rbxl", "demo-saved-v5.rbxl"])
        self.assertEqual(Path(self.stage.requests[0]["file"]), foreign)
        self.assertFalse(mcp.SAVED_HELD)

    def test_a_launch_holds_its_saved_copy_before_its_run_is_registered(self):
        with self.versions() as fetched:
            self.assertEqual(self.saved_run(1, 1), 1)
            launching = []
            path, origin, download = mcp.saved_place(self.game, "demo", hold=launching)
            self.assertEqual((path.name, origin["version"], download), ("demo-saved-v1.rbxl", 1, None))
            self.assertEqual((launching, mcp.SAVED_HELD), ([str(path)], {str(path): 1}))
            self.assertEqual(self.saved_run(2, 2), 2)
            self.assertEqual(self.names(), ["demo-saved-v1.rbxl", "demo-saved-v2.rbxl"], "the launch still needs v1")
            mcp.release_saved(launching)
            self.assertEqual((launching, mcp.SAVED_HELD), ([], {}))
            self.assertEqual(self.saved_run(2, 3), 3)
            self.assertEqual(self.names(), ["demo-saved-v2.rbxl"], "a cache hit also drops what nobody plays")
        self.assertEqual(fetched.call_count, 2)

    def test_captures_and_seeds_keep_only_the_newest_copy_that_nobody_uses(self):
        self.folder.mkdir(parents=True)
        (self.folder / "demo-saved-v43.rbxl").write_bytes(b"<roblox!43")
        ordinary = self.folder / "demo-saved-v40.rbxl"
        ordinary.write_bytes(b"<roblox!40")
        saved = self.game.state / "captures" / "saved"

        def names():
            return [int(path.stem.rpartition("v")[2]) for path in sorted(saved.iterdir())]

        def age(*versions):
            date = time.time() - mcp.SAVED_GRACE_SECONDS - 60
            for path in [saved / f"demo-saved-v{version}.rbxl" for version in versions] + [ordinary]:
                os.utime(path, (date, date))

        def capture(version, seconds, **options):
            self.game.cli.return_value = {"latest_version": version}
            return self.play(source="saved", seconds=seconds, steps=[{"capture": True}], **options)

        def seed(version):
            self.game.cli.return_value = {"latest_version": version}
            with mock.patch.object(playtest, "seed_assets", return_value={"ok": True}):
                return mcp.tool_seed_assets(self.game, {"source": "saved", "place": "demo", "asset_auth": "studio"})

        self.stage.release(2, 3, 4)
        with self.versions():
            playing = capture(41, 1, wait=0)["run_id"]
            self.assertTrue(self.stage.entered.acquire(timeout=10))
            age(41)
            capture(42, 2, wait=10)
            self.assertEqual(names(), [41, 42], "v41 is still playing")
            self.stage.release(1)
            self.play(run_id=playing, wait=10)
            capture(43, 3, wait=10)
            self.assertEqual(names(), [42], "v43 came from play/. Another server may have used v42 this hour")
            age(42)
            self.assertTrue(seed(44)["ok"])
            self.assertEqual(names(), [44])
            capture(45, 4, wait=10)
            age(44)
            self.assertTrue(seed(45)["ok"])
            self.assertEqual(names(), [45], "a copy that is already here drops the older ones too")
        self.assertTrue(ordinary.is_file(), "ordinary runs drop their own copies")
        self.assertFalse(mcp.SAVED_HELD)

    def test_a_failed_launch_gives_its_saved_copy_back(self):
        with self.versions():
            self.assertEqual(self.saved_run(1, 1), 1)
            with self.assertRaisesRegex(mcp.ToolError, "seconds must be"):
                self.play(source="saved", seconds=0, wait=0)
            self.assertFalse(mcp.SAVED_HELD)
            self.assertFalse(mcp.PLAYS)
            self.assertFalse(mcp.PLAY_STARTING)
