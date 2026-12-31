import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import config, installation, mcp, play_queue, playtest


class Job:
    raise_if_cancelled = playtest.Job.raise_if_cancelled

    def __init__(self, workspace, **options):
        self.workspace = workspace
        self.options = options
        self.cancelled = self.seed_only = False
        self.queue_status = {}


CRASH = """
import json, os, sys
from pathlib import Path
from types import SimpleNamespace
from studioworkflow import installation, play_queue

home, project = map(Path, sys.argv[1:])
installation.user_home = lambda: home
job = SimpleNamespace(workspace=project, options={"task": "child"}, raise_if_cancelled=lambda: None)
with play_queue.reserve(job):
    print(json.dumps(play_queue.control(project, "status")), flush=True)
    extra = SimpleNamespace(workspace=project, options={}, raise_if_cancelled=lambda: None)
    try:
        with play_queue.reserve(extra):
            raise AssertionError("The parent's Play must count towards the machine limit")
    except TimeoutError as error:
        if "busy" not in str(error):
            raise
    os._exit(17)
"""


class PlayQueue(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.object(installation, "user_home", return_value=self.home))
        self.root = self.home / "first"
        self.other = self.home / "second"
        self.root.mkdir()
        self.other.mkdir()

    def clock(self, on_sleep=None):
        now = time.monotonic()
        delays = []

        def advance(delay):
            nonlocal now
            self.assertGreater(delay, 0)
            self.assertLess(len(delays), 20, "queue polling did not stop")
            delays.append(delay)
            now += delay
            if on_sleep:
                on_sleep()

        fake = SimpleNamespace(monotonic=lambda: now, sleep=advance)
        self.enterContext(mock.patch.object(play_queue, "time", fake))
        return delays

    def test_mcp_waiters_can_queue_behind_play_but_cannot_bypass_local_asset_slots(self):
        with mock.patch.object(mcp, "pending_plays", return_value={}), \
                mock.patch.dict(mcp.PLAY_STARTING, clear=True), mock.patch.dict(mcp.SEEDS_STARTING, clear=True):
            with mcp.play_slot(self.root, 1):
                with mcp.play_slot(self.root, 1, queued=True):
                    self.assertEqual(mcp.PLAY_STARTING[self.root], 2)
                with self.assertRaises(mcp.ToolError), mcp.play_slot(self.root, 1):
                    self.fail("An ordinary launch exceeded the workspace cap")
            with mcp.play_slot(self.root, 1, seeding=True):
                with self.assertRaises(mcp.ToolError), mcp.play_slot(self.root, 1, queued=True):
                    self.fail("An asset reservation was bypassed")
            self.assertFalse(mcp.SEEDS_STARTING)
            self.assertFalse(mcp.PLAY_STARTING)

    def test_machine_limit_spans_processes_and_a_crash_frees_only_the_dead_owner(self):
        play_queue.control(self.root, "configure", limit=2, confirm=True)
        play_queue.control(self.other, "configure", task="child", budget=1, confirm=True)
        with play_queue.reserve(Job(self.root, task="parent")):
            child = subprocess.run([sys.executable, "-c", CRASH, str(self.home), str(self.other)],
                                   cwd=Path(__file__).resolve().parents[1], stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, timeout=30)
            self.assertEqual(child.returncode, 17, child.stderr)
            during = json.loads(child.stdout)
            self.assertEqual((during["active"], during["project_active"]), (2, 1))
            self.assertCountEqual([item["task"] for item in during["owners"]], ["parent", "child"])
            after = play_queue.control(self.other, "status", task="child")
            self.assertEqual((after["active"], after["project_active"], after["remaining"]), (1, 0, 0))
            owner, = after["owners"]
            self.assertEqual((owner["task"], owner["pid"]), ("parent", os.getpid()))
            self.assertGreaterEqual(owner["elapsed_ms"], 0)
            with play_queue.reserve(Job(self.other)):
                self.assertEqual(play_queue.control(self.root, "status")["active"], 2)
        self.assertEqual(play_queue.control(self.root, "status")["owners"], [])

    def test_pause_keeps_active_runs_and_resume_gives_the_first_waiter_priority(self):
        job = Job(self.other, task="waiting", queue_wait=10)

        def resume():
            status = play_queue.control(self.root, "status")
            self.assertEqual((status["active"], status["waiting"]), (1, 1))
            entry, = status["queue"]
            self.assertEqual((entry["task"], entry["position"]), ("waiting", 1))
            self.assertTrue(job.queue_status["paused"])
            self.assertEqual(job.queue_status["position"], 1)
            play_queue.control(self.root, "resume", confirm=True)
            with self.assertRaisesRegex(TimeoutError, "busy"), play_queue.reserve(Job(self.root)):
                self.fail("A new request jumped ahead of the waiter")

        self.clock(resume)
        play_queue.control(self.root, "configure", limit=2, confirm=True)
        with play_queue.reserve(Job(self.root)):
            play_queue.control(self.root, "pause", confirm=True)
            with self.assertRaisesRegex(TimeoutError, "paused"), play_queue.reserve(Job(self.other)):
                self.fail("A paused queue admitted a new Play")
            with play_queue.reserve(job):
                status = play_queue.control(self.other, "status")
                self.assertEqual((status["active"], status["waiting"]), (2, 0))
                self.assertGreater(job.queue_status["queue_ms"], 0)
                self.assertEqual(job.queue_status["reason"], "paused")
                self.assertNotIn("position", job.queue_status)

    def test_waiter_for_a_full_project_does_not_block_unrelated_projects(self):
        for path, maximum in ((self.root, 1), (self.other, 3)):
            settings = {"places": {"main": {"place_id": 123}}, "play_test": {"max_project_plays": maximum}}
            (path / config.CONFIG_NAME).write_text(json.dumps(settings), encoding="utf-8")
        job = Job(self.other, task="queued", queue_wait=10)
        unrelated = self.home / "third"
        unrelated.mkdir()

        def cancel():
            with play_queue.reserve(Job(unrelated)):
                status = play_queue.control(self.other, "status")
                self.assertEqual((status["active"], status["project_active"], status["waiting"]), (2, 1, 1))
            job.cancelled = True

        self.clock(cancel)
        play_queue.control(self.root, "configure", limit=2, task="queued", budget=1, confirm=True)
        with play_queue.reserve(Job(self.root)):
            with self.assertRaises(playtest.Cancelled), play_queue.reserve(job):
                self.fail("A cancelled Play began")
            self.assertEqual(job.queue_status["reason"], "project limit of 1")
            status = play_queue.control(self.root, "status", task="queued")
            self.assertEqual((status["active"], status["waiting"], status["remaining"]), (1, 0, 1))

    def test_timeout_backs_off_and_does_not_charge_the_waiter(self):
        delays = self.clock()
        play_queue.control(self.root, "configure", limit=1, task="late", budget=1, confirm=True)
        with play_queue.reserve(Job(self.other)):
            late = Job(self.root, queue_wait=2, task="late")
            with self.assertRaises(TimeoutError), play_queue.reserve(late):
                self.fail("A full queue admitted another Play")
            self.assertEqual(late.queue_status["reason"], "computer limit of 1")
            self.assertAlmostEqual(sum(delays), 2, places=4)
            self.assertGreater(max(delays), delays[0])
            self.assertLessEqual(max(delays), 0.5)
            status = play_queue.control(self.root, "status", task="late")
            self.assertEqual((status["waiting"], status["remaining"]), (0, 1))

    def test_waiting_play_rechecks_budget_before_starting(self):
        def close_budget():
            play_queue.control(self.root, "configure", task="changed", budget=0, confirm=True)
            play_queue.control(self.root, "resume", confirm=True)

        self.clock(close_budget)
        play_queue.control(self.root, "pause", confirm=True)
        job = Job(self.root, task="changed", queue_wait=10)
        with self.assertRaisesRegex(ValueError, "budget"), play_queue.reserve(job):
            self.fail("A waiter used a stale budget")
        status = play_queue.control(self.root, "status", task="changed")
        self.assertEqual((status["active"], status["waiting"], status["tasks"]["changed"]["used"]), (0, 0, 0))

    def test_failure_after_admission_releases_the_slot_but_consumes_the_budget(self):
        play_queue.control(self.root, "configure", limit=1, task="check", budget=1, confirm=True)
        with self.assertRaisesRegex(RuntimeError, "prepare failed"), play_queue.reserve(Job(self.root, task="check")):
            raise RuntimeError("prepare failed")
        with self.assertRaisesRegex(ValueError, "budget"), play_queue.reserve(Job(self.root, task="check")):
            self.fail("An exhausted task ran twice")
        with play_queue.reserve(Job(self.root)):
            self.assertEqual(play_queue.control(self.root, "status")["active"], 1)

    def test_seed_and_workspace_free_calls_do_not_enter_the_queue(self):
        seed = Job(self.root)
        seed.seed_only = True
        with mock.patch.object(play_queue.play_budget, "directory", side_effect=AssertionError("queue touched")):
            with play_queue.reserve(seed), play_queue.reserve(Job(None)):
                self.assertEqual(seed.queue_status, {})
