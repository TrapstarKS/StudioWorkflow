from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import config, mcp, play_budget, play_queue, supervisor


class WaitingPlays(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.object(supervisor, "_private_dir", return_value=base))
        self.folder = play_budget.directory()
        self.root = base / "game"
        self.root.mkdir()
        self.settings = self.root / config.CONFIG_NAME
        self.settings.write_text(json.dumps({"places": {"main": {"place_id": 101}}}), encoding="utf-8")
        self.now = 1000
        self.steps = 0
        self.on_sleep = None
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.advance)
        self.enterContext(mock.patch.object(play_queue, "time", clock))
        self.enterContext(mock.patch.object(supervisor, "time", SimpleNamespace(monotonic=clock.monotonic,
                                                                              sleep=self.fail)))

    def advance(self, delay):
        self.assertGreater(delay, 0)
        self.now += delay
        self.steps += 1
        if self.on_sleep:
            self.on_sleep()

    def job(self, **options):
        return SimpleNamespace(workspace=self.root, options=options, raise_if_cancelled=lambda: None,
                               cancelled=False, elapsed=lambda: 1)

    def earlier(self, number):
        path = self.folder / f"ticket-{number:024x}.lock"
        stream = self.enterContext(path.open("x+b"))
        play_queue.lock_file(stream, blocking=False)
        play_queue._publish(stream, play_budget.check(self.root), "first", self.now - number, None)
        return stream

    def test_full_machine_skips_other_waiters_and_reuses_validation_of_identical_bytes(self):
        play_queue.control(self.root, "configure", limit=1, confirm=True)
        with play_queue.reserve(self.job()):
            for number in range(1, 10):
                self.earlier(number)
            job = self.job(queue_wait=2)
            with mock.patch.object(play_queue, "_live", wraps=play_queue._live) as scans, \
                    mock.patch.object(play_budget, "_decode", wraps=play_budget._decode) as decoded:
                with self.assertRaisesRegex(TimeoutError, "expired"), play_queue.reserve(job):
                    self.fail("A waiter bypassed a full machine")
            self.assertGreater(self.steps, 3)
            self.assertEqual(scans.call_count, 1)
            self.assertEqual(decoded.call_count, 2)
            self.assertEqual(job.queue_status["position"], 10)

    def test_released_owner_triggers_full_priority_check_before_charging(self):
        play_queue.control(self.root, "configure", limit=1, task="later", budget=1, confirm=True)
        with ExitStack() as active:
            active.enter_context(play_queue.reserve(self.job()))
            earlier = self.earlier(1)
            job = self.job(queue_wait=2, task="later")

            def release():
                if self.steps == 1:
                    active.close()
                elif self.steps == 2:
                    self.assertEqual(job.queue_status["position"], 2)
                    self.assertEqual(play_budget.check(self.root, "later")["remaining"], 1)
                    earlier.close()

            self.on_sleep = release
            with play_queue.reserve(job):
                self.assertEqual(self.steps, 2)
                self.assertEqual(play_budget.check(self.root, "later")["remaining"], 0)

    def test_another_scanner_can_reap_the_owner_before_the_waiter_wakes(self):
        play_queue.control(self.root, "configure", limit=1, confirm=True)
        with ExitStack() as active:
            active.enter_context(play_queue.reserve(self.job()))

            def reap():
                active.close()
                self.assertEqual(play_queue.control(self.root, "status")["active"], 0)

            self.on_sleep = reap
            with play_queue.reserve(self.job(queue_wait=1)):
                self.assertEqual(self.steps, 1)

    def rewrite(self, path, before, after):
        info = path.stat()
        data = path.read_bytes()
        self.assertIn(before, data)
        path.write_bytes(data.replace(before, after))
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))

    def test_same_size_project_change_is_detected_even_while_paused(self):
        play_queue.control(self.root, "pause", confirm=True)
        self.on_sleep = lambda: self.rewrite(self.settings, b"101", b"102")
        with self.assertRaisesRegex(ValueError, "project changed"), play_queue.reserve(self.job(queue_wait=1)):
            self.fail("A waiting ticket followed a changed project")
        self.assertEqual(self.steps, 1)

    def test_project_capacity_is_rechecked_while_the_owner_is_still_live(self):
        def raise_limit():
            if self.steps == 2:
                self.rewrite(self.settings, b'"max_project_plays": 1', b'"max_project_plays": 2')

        with play_queue.reserve(self.job()):
            settings = {"places": {"main": {"place_id": 101}}, "play_test": {"max_project_plays": 1}}
            self.settings.write_text(json.dumps(settings), encoding="utf-8")
            self.on_sleep = raise_limit
            with mock.patch.object(play_queue, "_live", wraps=play_queue._live) as scans, \
                    play_queue.reserve(self.job(queue_wait=1)):
                self.assertEqual(self.steps, 2)
                self.assertEqual(scans.call_count, 2)

    def test_same_size_budget_change_is_detected_even_while_paused(self):
        play_queue.control(self.root, "configure", task="later", budget=1, confirm=True)
        play_queue.control(self.root, "pause", confirm=True)
        self.on_sleep = lambda: self.rewrite(self.folder / "policy.json", b'"budget":1', b'"budget":0')
        with self.assertRaisesRegex(ValueError, "budget"), play_queue.reserve(self.job(task="later", queue_wait=1)):
            self.fail("A waiter ignored an exhausted budget")
        self.assertEqual(self.steps, 1)

    def test_mcp_refreshes_position_on_demand_and_never_waits_for_a_busy_gate(self):
        play_queue.control(self.root, "pause", confirm=True)
        earlier = self.earlier(1)
        job = self.job(queue_wait=2)

        def position():
            return mcp.play_answer("waiting", job, 0, False)["queue"]["position"]

        def check():
            if self.steps == 1:
                earlier.close()
                self.assertEqual(position(), 2)
            if self.steps == 4:
                with supervisor._election(self.folder / "admission.lock", self.now + 1):
                    self.assertEqual(position(), 2)
                with mock.patch.object(play_queue, "_live", wraps=play_queue._live) as scans:
                    self.assertEqual(position(), 1)
                    self.assertEqual(position(), 1)
                    self.assertEqual(scans.call_count, 1)
                play_queue.control(self.root, "resume", confirm=True)

        self.on_sleep = check
        with mock.patch.object(mcp, "wait_for_play", return_value=False), play_queue.reserve(job):
            self.assertEqual(self.steps, 4)
            self.assertNotIn("position", job.queue_status)
