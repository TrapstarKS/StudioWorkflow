"""Priority of a waiting Play when its workspace changes the project limit."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import config, play_queue, supervisor


class WaitingLimitTests(unittest.TestCase):
    def test_later_project_can_use_only_a_slot_the_waiter_cannot_take(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.object(supervisor, "_private_dir", return_value=home))
        root, other = home / "first", home / "second"
        root.mkdir()
        other.mkdir()

        def reserve(workspace, **options):
            job = SimpleNamespace(workspace=workspace, options=options, raise_if_cancelled=lambda: None)
            return play_queue.reserve(job)

        def project_limit(limit):
            settings = {"play_test": {"max_project_plays": limit}}
            (root / config.CONFIG_NAME).write_text(json.dumps(settings), encoding="utf-8")

        now = sleeps = 0

        def advance(delay):
            nonlocal now, sleeps
            now += delay
            sleeps += 1
            if sleeps == 1:
                project_limit(1)
                play_queue.control(root, "configure", limit=2, confirm=True)
            elif sleeps == 2:
                with reserve(other):
                    status = play_queue.control(root, "status", task="later")
                    self.assertEqual((status["active"], status["waiting"], status["remaining"]), (2, 1, 1))
                    self.assertEqual(status["queue"][0]["queue_ms"], round(now * 1000))
                play_queue.control(root, "configure", limit=1, confirm=True)
                project_limit(2)
            else:
                self.assertEqual(sleeps, 3)
                play_queue.control(root, "configure", limit=2, confirm=True)
                with self.assertRaisesRegex(TimeoutError, "busy"), reserve(other):
                    self.fail("A later project bypassed an eligible waiter")

        clock = SimpleNamespace(monotonic=lambda: now, sleep=advance)
        self.enterContext(mock.patch.object(play_queue, "time", clock))
        self.enterContext(mock.patch.object(supervisor, "time", SimpleNamespace(monotonic=clock.monotonic,
                                                                              sleep=self.fail)))
        project_limit(2)
        play_queue.control(root, "configure", limit=1, task="later", budget=1, confirm=True)
        with reserve(root), reserve(root, task="later", queue_wait=2):
            self.assertEqual(sleeps, 3)
            status = play_queue.control(root, "status", task="later")
            self.assertEqual((status["project_active"], status["waiting"], status["remaining"]), (2, 0, 0))
