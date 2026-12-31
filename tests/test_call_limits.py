"""A client drops a request after a minute. What takes longer goes on, and the answer says so."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.error import HTTPError

from studioworkflow import (config, edit_owner, mcp, mcp_jobs, observer_save, opencloud, packages, studio,
                            studio_lifecycle)
from test_mcp_concurrency import until


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / config.CONFIG_NAME).write_text(json.dumps(
            {"version": 1, "port": 32123, "installation_id": "0123456789abcdef", "auto_sync": True,
             "minimum_observer_protocol": 2, "places": {"main": {"place_id": 1}}}), encoding="utf-8")
        self.game = mcp.Game(self.root)
        self.game.state.mkdir()
        self.addCleanup(self.game.close)
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.object(mcp_jobs, "_JOBS", {}))
        self.gate = threading.Event()
        self.addCleanup(mcp_jobs.drain, 30)  # a job still holds files of the folder above
        self.addCleanup(self.gate.set)

    def ask(self, tool, request_id=1, /, **arguments):
        """The reply as a client reads it, through the request loop."""
        replies = []
        mcp.respond(self.game, {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                                "params": {"name": tool, "arguments": arguments}}, replies.append)
        return replies[0]["result"] if replies else None

    def value(self, reply):
        return json.loads(reply["content"][0]["text"])


class CallLimitTests(Case):
    def test_an_open_that_ends_in_time_answers_as_it_always_did(self):
        opened = {"observer": {"stopped": False}, "studio": {"state": "ready"}, "note": "Check status"}
        with mock.patch.object(mcp, "studio_locked", return_value=opened) as locked:
            self.assertEqual(self.value(self.ask("studio", action="open")), opened)
            self.assertEqual(mcp.tool_studio(self.game, {"action": "open"}), opened)
        self.assertEqual(locked.call_count, 2)
        self.assertEqual(mcp_jobs._JOBS, {})

    def test_a_refusal_keeps_its_text_and_code(self):
        refused = edit_owner.refusal(edit_owner.View("recovering", why="session_mismatch"), mcp.ToolError)
        with mock.patch.object(mcp, "studio_locked", side_effect=refused):
            reply = self.ask("studio", action="close")
            with self.assertRaises(mcp.ToolError):
                mcp.tool_studio(self.game, {"action": "close"})
        self.assertTrue(reply["isError"])
        self.assertEqual(reply["content"][0]["text"], f"ToolError: {refused}")
        self.assertEqual((reply["_meta"]["code"], reply["_meta"]["action"]),
                         ("session_mismatch", edit_owner.REASONS["session_mismatch"][1]))
        self.assertEqual(mcp_jobs._JOBS, {})

    def test_an_open_or_close_that_takes_longer_hands_over_a_job(self):
        loading = threading.Event()

        def slow(game, a):
            self.assertIsNot(game, self.game)
            self.assertTrue(studio_lifecycle.status(self.game, "main")["active"])
            mcp_jobs.callback()({"phase": "loading"})
            loading.set()
            self.gate.wait(30)
            return {"state": "ready"}
        with (mock.patch.object(mcp, "CALL_SECONDS", 0.2), mock.patch.object(mcp, "studio_locked", side_effect=slow) as locked):
            first = self.value(self.ask("studio", action="open"))
            self.assertEqual(first["state"], "running")
            self.assertIn("goes on by itself", first["note"])
            self.assertTrue(loading.wait(30))
            seen = self.value(self.ask("studio", 4, action="wait", job_id=first["job_id"], wait=0))
            self.assertEqual((seen["state"], seen["phase"]), ("running", "loading"))
            again = self.ask("studio", 2, action="open")
            self.assertTrue(again["isError"])
            self.assertEqual(again["_meta"]["code"], "studio_busy")
            self.assertIn(first["job_id"], again["_meta"]["action"])
            self.gate.set()
            done = self.value(self.ask("studio", 3, action="wait", job_id=first["job_id"], wait=30))
        self.assertEqual((done["state"], done["result"]), ("finished", {"state": "ready"}))
        locked.assert_called_once()

    def test_settling_a_save_hands_over_a_job_while_the_version_downloads(self):
        with (mock.patch.object(mcp, "CALL_SECONDS", 0.2),
              mock.patch.object(mcp, "studio_locked", side_effect=lambda *_: self.gate.wait(30) and {"state": "saved"})):
            first = self.value(self.ask("studio", action="resolve_save"))
            self.assertEqual((first["state"], first["action"]), ("running", "resolve_save"))
            self.gate.set()
            done = self.value(self.ask("studio", 3, action="wait", job_id=first["job_id"], wait=30))
        self.assertEqual((done["state"], done["result"]), ("finished", {"state": "saved"}))

    def test_a_save_through_the_file_menu_hands_over_a_job_and_is_never_asked_twice(self):
        answer = {"place": "main", "via": "file_menu", "state": "saved", "version": 12}
        with (mock.patch.object(mcp, "SLOW_SAVE", True), mock.patch.object(mcp, "CALL_SECONDS", 0.2),
              mock.patch.object(mcp, "run_cli", side_effect=lambda *_: self.gate.wait(30) and dict(answer)) as asked):
            first = self.value(self.ask("studio", action="save"))
            self.assertEqual((first["state"], first["action"]), ("running", "save"))
            self.assertEqual(self.ask("studio", 2, action="save")["_meta"]["code"], "studio_busy")
            self.gate.set()
            done = self.value(self.ask("studio", 3, action="wait", job_id=first["job_id"], wait=30))
            self.assertEqual((done["result"]["state"], done["result"]["receipt_confirmed"]), ("saved", False))
            asked.assert_called_once()
            # change holds the place while it saves, so no other thread could do it.
            with studio_lifecycle.operation(self.game, "main", "change"):
                self.assertEqual(self.value(self.ask("studio", 4, action="save"))["version"], 12)
        self.assertFalse(mcp_jobs.running(self.root, "main"))

    def test_a_job_that_was_handed_over_keeps_the_code_of_its_refusal(self):
        def slow(game, a):
            self.gate.wait(30)
            raise edit_owner.refusal(None, mcp.ToolError, code="workspace_changed")
        with mock.patch.object(mcp, "CALL_SECONDS", 0), mock.patch.object(mcp, "studio_locked", side_effect=slow):
            job = self.value(self.ask("studio", action="close"))["job_id"]
            self.gate.set()
            result = self.value(self.ask("studio", 2, action="wait", job_id=job, wait=30))["result"]
        self.assertEqual((result["ok"], result["code"], result["state"]), (False, "workspace_changed", "unconfirmed"))
        self.assertEqual(result["action"], edit_owner.REASONS["workspace_changed"][1])

    def test_the_end_of_a_close_is_told_after_the_server_that_ran_it_is_gone(self):
        def slow(game, a):
            studio_lifecycle.phase(game, "main", "requesting_close")
            self.gate.wait(30)
            with studio_lifecycle.operation(game, "main", "close") as operation:
                operation.finish({"state": "closed"})
            return {"state": "closed"}
        with mock.patch.object(mcp, "CALL_SECONDS", 0), mock.patch.object(mcp, "studio_locked", side_effect=slow):
            job = self.value(self.ask("studio", action="close"))["job_id"]
            jobs, asked = dict(mcp_jobs._JOBS), dict(action="wait", job_id=job, wait=0)
            until(lambda: studio_lifecycle.status(self.game, "main").get("phase") == "requesting_close")
            with mock.patch.dict(mcp_jobs._JOBS, clear=True):  # another server of the same workspace
                running = self.value(self.ask("studio", 2, **asked))
                self.assertEqual((running["state"], running["recorded"], running["action"]), ("running", True, "close"))
            self.gate.set()
            self.assertTrue(jobs[job].done.wait(30))
            with mock.patch.dict(mcp_jobs._JOBS, clear=True):
                ended = self.value(self.ask("studio", 3, **asked))
                self.assertEqual((ended["state"], ended["job_id"], ended["result"]["state"]), ("finished", job, "closed"))
                self.assertIn("Do not repeat", ended["result"]["next"])
                other = self.ask("studio", 4, action="wait", job_id="studio-" + "0" * 32, wait=0)
        self.assertIn("Unknown Studio job", other["content"][0]["text"])

    def test_an_edit_of_a_place_whose_close_was_handed_over_is_refused(self):
        with (mock.patch.object(mcp, "CALL_SECONDS", 0.2), mock.patch("studioworkflow.mcp_route.studio_running", return_value=True),
              mock.patch.object(mcp, "studio_locked", side_effect=lambda game, a: self.gate.wait(30) and {})):
            job = self.value(self.ask("studio", action="close"))["job_id"]
            edit = self.ask("set_properties", 2, path="Workspace.Part", properties={"Name": "Other"})
        self.assertEqual((edit["_meta"]["code"], edit["_meta"]["action"]), ("studio_busy", f"studio action=wait job_id={job}"))
        self.assertIn("Nothing was sent", edit["content"][0]["text"])

    def test_a_cancelled_open_never_launches_studio(self):
        started, seen = threading.Event(), []

        def before_launch(game, a):
            started.set()
            self.gate.wait(30)
            seen.append(mcp.CALLS.gave_up())
            return {}
        with mock.patch.object(mcp, "studio_locked", side_effect=before_launch):
            answered = threading.Thread(target=lambda: seen.append(self.ask("studio", 7, action="open")))
            answered.start()
            self.assertTrue(started.wait(30))
            mcp.CALLS.cancel(7)
            answered.join(30)
            self.gate.set()
            mcp_jobs.drain(30)
        self.assertEqual(seen, [None, True])

    def test_the_server_waits_for_a_job_before_it_ends(self):
        with mock.patch.object(mcp, "studio_locked", side_effect=lambda game, a: self.gate.wait(30) and {"state": "closed"}):
            handle = mcp.tool_studio(self.game, {"action": "close", "background": True})
            threading.Timer(0.05, self.gate.set).start()
            mcp_jobs.drain(30)
        self.assertEqual(mcp_jobs._JOBS[handle["job_id"]].result, {"state": "closed"})

    def test_a_wait_for_saved_files_ends_before_the_client_gives_up(self):
        waits = []

        def pending(game, a, place, paths):
            waits.append(a["timeout"])
            return [{"path": path, "state": "pending", "note": "Not confirmed"} for path in paths], 0.0, None
        with mock.patch.object(mcp, "wait_synced", side_effect=pending):
            for asked in ({}, {"timeout": 300}, {"timeout": 20}):
                self.ask("wait_synced", paths=["A.luau"], **asked)
            self.assertEqual(waits, [50, 50, 20])
            mcp.tool_wait_synced(self.game, {"paths": ["A.luau"], "timeout": 300})  # the command line has no such client
            mcp.wait_for_change(self.game, {"paths": ["A.luau"], "timeout": 120})
            self.assertEqual(waits[3:], [300, 120])
            with mock.patch.object(mcp, "CALL_SECONDS", 0):
                cut = self.value(self.ask("wait_synced", paths=["A.luau"], timeout=300))
        self.assertIn("goes on by itself", cut["continues"])
        self.assertFalse(cut["all_synced"])

    def test_a_file_that_nothing_will_send_is_not_said_to_go_on(self):
        for sync, goes_on in (("held", False), ("blocked", False), ("package", False), ("waiting", True)):
            rows = [{"path": "A.luau", "state": "pending", "sync": sync, "note": "Not confirmed"}]
            with (self.subTest(sync=sync), mock.patch.object(mcp, "CALL_SECONDS", 0),
                  mock.patch.object(mcp, "wait_synced", return_value=(rows, 0.0, None))):
                self.assertEqual("continues" in self.value(self.ask("wait_synced", paths=["A.luau"])), goes_on)

    def test_a_job_that_ends_as_the_limit_passes_answers_with_its_outcome(self):
        snapshot = mcp_jobs.Job.snapshot

        def late(job):
            self.gate.set()
            job.done.wait(30)
            return snapshot(job)
        with (mock.patch.object(mcp, "CALL_SECONDS", 0), mock.patch.object(mcp_jobs.Job, "snapshot", late),
              mock.patch.object(mcp, "studio_locked", side_effect=lambda game, a: self.gate.wait(30) and {"state": "closed"})):
            self.assertEqual(self.value(self.ask("studio", action="close")), {"state": "closed"})
        self.assertEqual(mcp_jobs._JOBS, {})

    def test_a_server_that_ends_stops_its_plays_before_it_waits_for_studio(self):
        code = ("import sys\nfrom studioworkflow import mcp, mcp_jobs\norder = []\n"
                "mcp.cancel_plays = lambda: order.append('plays')\nmcp_jobs.drain = lambda seconds: order.append('studio')\n"
                "mcp.serve(None)\nsys.stderr.write(' '.join(order))")
        environment = {**os.environ, "PYTHONPATH": str(Path(mcp.__file__).parents[1]), "STUDIOWORKFLOW_ROOT": str(self.root)}
        done = subprocess.run([sys.executable, "-c", code], env=environment, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=60)
        self.assertIn("plays studio", done.stderr)

    def test_a_connect_never_waits_past_the_limit_and_says_that_the_join_goes_on(self):
        process = mock.Mock(**{"poll.return_value": None})
        (self.game.state / "tc-main.observer.lock").touch()
        with (mock.patch.object(mcp, "CALL_SECONDS", 0.6), mock.patch.object(mcp, "spawn", return_value=process) as spawn,
              mock.patch.object(mcp, "observer_binary", return_value=Path("synthetic")),
              mock.patch.object(mcp, "hold_lease", return_value=1),
              mock.patch.object(observer_save, "_held", return_value=False),
              mock.patch("studioworkflow.studio.studio_pids", return_value=[]),
              mock.patch.object(self.game, "ensure_bridge", return_value=False) as ensure):
            result = self.value(self.ask("connect", rebuild=False, timeout=3600))
            spawn.assert_called_once()
            ensure.side_effect = lambda: time.sleep(0.7)  # what came before the join counts too
            self.assertLess(self.value(self.ask("connect", 2, rebuild=False))["waited_seconds"], 0.4)
        self.assertFalse(result["connected"])
        self.assertLess(result["waited_seconds"], 30)
        self.assertIn("goes on by itself", result["note"])


CLOUD_WRITES = (
    ("experience", {"action": "publish"}), ("experience", {"action": "restart_servers"}),
    ("experience", {"action": "update_place", "displayName": "New"}), ("packages", {"action": "publish", "package": "5"}),
    ("cloud_luau", {"script": "return 1"}), ("game_passes", {"action": "update", "id": "5", "price": 3}),
    ("developer_products", {"action": "create", "name": "Gems"}), ("badges", {"action": "create", "name": "B"}),
    ("badges", {"action": "update", "id": "5", "enabled": False}), ("bans", {"action": "ban", "user_id": "9"}),
    ("datastore", {"action": "increment", "store": "S", "key": "k", "amount": 5}),
    ("publish_message", {"topic": "t", "message": "m"}))


class CloudLimitTests(Case):
    """The writes to Open Cloud, through the request loop."""

    def setUp(self):
        super().setUp()
        self.cloud = object.__new__(opencloud.OpenCloud)
        self.cloud.key, self.cloud.calls = "key", mcp.CALLS
        self.enterContext(mock.patch.object(mcp.Game, "cloud", return_value=self.cloud))
        self.enterContext(mock.patch.object(mcp.Game, "universe", return_value=9))

    def slow(self, *_, **__):
        if threading.current_thread().name.startswith("studio-"):  # only a job may outlast the call
            self.gate.wait(30)
        return {"path": "tasks/7", "state": "COMPLETE", "value": 5}

    def test_a_write_that_outlasts_the_call_hands_over_a_job_and_is_not_sent_twice(self):
        for name, arguments in CLOUD_WRITES:
            self.gate.clear()
            with (self.subTest(name=name, arguments=arguments), mock.patch.object(mcp, "CALL_SECONDS", 0.2),
                  mock.patch.object(self.cloud, "call", side_effect=self.slow) as sent,
                  mock.patch.object(mcp, "run_cli", side_effect=self.slow) as ran):
                first = self.value(self.ask(name, confirm=True, **arguments))
                self.assertEqual(first["state"], "running")
                self.assertIn("Do not repeat it", first["note"])
                again = self.ask(name, 2, confirm=True, **arguments)
                self.assertEqual((again["_meta"]["code"], again["_meta"]["action"]),
                                 ("studio_busy", f"studio action=wait job_id={first['job_id']}"))
                self.assertEqual(sent.call_count + ran.call_count, 1)
                self.gate.set()
                done = self.value(self.ask("studio", 3, action="wait", job_id=first["job_id"], wait=30))
                self.assertEqual(done["state"], "finished")
                self.assertNotIn("error", done["result"])

    def test_a_write_in_time_answers_as_it_always_did_beside_a_studio_that_opens(self):
        with (mock.patch.object(self.cloud, "call", return_value={"value": 5}),
              mock.patch.object(mcp, "studio_locked", side_effect=lambda game, a: self.gate.wait(30) and {})):
            with mock.patch.object(mcp, "CALL_SECONDS", 0.2):
                opening = self.value(self.ask("studio", action="open"))
            entry = {"action": "increment", "store": "S", "key": "k", "amount": 5, "confirm": True}
            self.assertEqual(self.value(self.ask("datastore", 2, **entry)), {"value": 5})
            self.assertEqual(mcp_jobs.running(self.game.root, "main").id, opening["job_id"])

    def test_cloud_code_hands_over_its_task_before_the_client_gives_up(self):
        now, sent = [0.0], []

        def call(method, path, **_):
            sent.append(method)
            now[0] += 0.3
            return {"path": "tasks/7", "state": "PROCESSING"}
        clock = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
        with mock.patch.object(opencloud, "time", clock), mock.patch.object(self.cloud, "call", side_effect=call):
            for wait, limit in (({}, 46), ({"wait": 300}, 46), ({"wait": 5}, 6)):
                now[0], sent[:] = 0.0, []
                result = self.value(self.ask("cloud_luau", script="return 1", confirm=True, **wait))
                with self.subTest(wait=wait):
                    self.assertEqual((result["task"], result["state"]), ("tasks/7", "PROCESSING"))
                    self.assertIn("Do not run it again", result["note"])
                    self.assertLessEqual(now[0], limit)
                    self.assertEqual(sent.count("POST"), 1)
            now[0] = 0.0
            mcp.call_tool(self.game, "cloud_luau", {"script": "return 1", "confirm": True, "wait": 90})
            self.assertGreater(now[0], 89)  # the command line has no such client

    def test_the_time_in_line_counts(self):
        real, waits = mcp.Calls.begin, []

        def begin(calls, *arguments):
            answer = real(calls, *arguments)
            calls.current().began -= 40
            return answer
        with (mock.patch.object(mcp.Calls, "begin", begin),
              mock.patch.object(mcp_jobs, "answer", side_effect=lambda *arguments: waits.append(arguments[4]) or arguments[3]()),
              mock.patch.object(self.cloud, "run_luau", return_value={}) as run):
            self.ask("cloud_luau", script="return 1", confirm=True)
        self.assertLessEqual(waits[0], 10)
        self.assertLessEqual(run.call_args.kwargs["wait_seconds"], 5)


class CancelledWrites(Case):
    """Nothing leaves after the client cancelled. Its reply is dropped, so nobody would know."""

    def cancelled(self, tool, **arguments):
        launch, jobs = mcp_jobs._launch, []
        with mock.patch.object(mcp_jobs, "_launch", side_effect=lambda *given: jobs.append(launch(*given)) or jobs[0]):
            self.assertIsNone(self.ask(tool, 7, confirm=True, **arguments))
        (job,) = jobs
        self.assertTrue(job.done.wait(30))
        self.assertEqual((job.result["code"], job.result["state"]), ("cancelled", "cancelled"))
        self.assertIn("Nothing was sent", job.result["message"])

    def test_a_publish_cancelled_while_the_place_downloads(self):
        def download(*_, **__):
            mcp.CALLS.cancel(7)
            return b"<roblox!x"
        with (mock.patch.object(packages, "read_key", return_value="key"), mock.patch.object(studio, "universe_of", return_value=9),
              mock.patch.object(studio, "save_status", return_value={"latest_version": 40, "safe_to_close": True}),
              mock.patch.object(studio, "latest_saved_version", return_value=7),
              mock.patch.object(studio, "download_place", side_effect=download), mock.patch.object(studio, "upload_place") as upload):
            self.cancelled("experience", action="publish")
        upload.assert_not_called()

    def test_a_restart_cancelled_while_the_universe_is_looked_up(self):
        with (mock.patch.object(packages, "read_key", return_value="key"), mock.patch.object(packages, "call") as sent,
              mock.patch.object(studio, "universe_of", side_effect=lambda _: mcp.CALLS.cancel(7) or 9)):
            self.cancelled("experience", action="restart_servers")
        sent.assert_not_called()

    def test_a_package_cancelled_while_studio_exports_it(self):
        with (mock.patch.object(packages, "read_key", return_value="key"), mock.patch.object(packages, "upload") as upload,
              mock.patch("studioworkflow.bridge.Workspace.require_ready"),
              mock.patch.object(packages.time, "sleep", side_effect=lambda _: mcp.CALLS.cancel(7))):
            self.cancelled("packages", action="publish", package="555")
        upload.assert_not_called()

    def test_a_write_cancelled_before_it_leaves_or_while_the_rate_limit_holds_it(self):
        limited = HTTPError("https://example.invalid", 429, "", {}, io.BytesIO())
        for early, tries in ((True, 0), (False, 1)):
            cloud = object.__new__(opencloud.OpenCloud)
            cloud.key, cloud.calls = "key", mcp.CALLS

            def universe(*_, early=early):
                if early:
                    mcp.CALLS.cancel(7)
                return 9
            with (self.subTest(early=early), mock.patch.object(mcp.Game, "cloud", return_value=cloud),
                  mock.patch.object(mcp.Game, "universe", side_effect=universe), mock.patch.object(opencloud, "tls_context"),
                  mock.patch.object(opencloud.time, "sleep", side_effect=lambda _: mcp.CALLS.cancel(7)),
                  mock.patch.object(opencloud, "urlopen", side_effect=[limited, AssertionError]) as sent):
                self.cancelled("datastore", action="increment", store="S", key="k", amount=500)
                self.assertEqual(sent.call_count, tries)


if __name__ == "__main__":
    unittest.main()
