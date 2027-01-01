"""The two Play protocols share a pool, but each start and reply belongs to one job."""

from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_pool as pool, play_process


class WorkerReplies(unittest.TestCase):
    def setUp(self):
        def start(worker, *_):
            worker.process = SimpleNamespace(poll=lambda: None)
            return True

        def key(workspace, binary, request, *_, **kwargs):
            return SimpleNamespace(studio="asset_auth" in request, workspace=(workspace,), binary=(binary,))

        self.enterContext(mock.patch.object(pool, "_key", key))
        self.enterContext(mock.patch.object(pool, "_workers", []))
        self.enterContext(mock.patch.object(pool, "_unsupported_studio", {}))
        self.enterContext(mock.patch.object(pool, "_sweep"))
        self.enterContext(mock.patch.object(pool._Worker, "close"))
        self.enterContext(mock.patch.object(pool._Worker, "start", start))
        self.exchange = self.enterContext(mock.patch.object(pool._Worker, "exchange", autospec=True))

    def dispatch(self, probe, studio=False):
        job = SimpleNamespace(workspace="here", lock=threading.Lock(), _io_ready=threading.Event(),
                              raise_if_cancelled=mock.Mock())
        request = {"file": "place.rbxl", "probe": probe}
        command = ["play_test"]
        if studio:
            request["asset_auth"] = "studio"
            command += ["--asset-auth", "studio"]
        return pool.run(job, command, request, json.dumps(request), time.monotonic() + 30, {"TMPDIR": "tmp"})

    def test_a_broken_guest_reply_does_not_affect_a_concurrent_play(self):
        waiting = threading.Barrier(2)

        def exchange(worker, job, wire, deadline):
            waiting.wait(5)
            probe = json.loads(wire)["probe"]
            frame = {"seq": worker.count, "retire": True, "result": {"ok": True, "probe": probe}}
            if probe == "first":
                frame["prepared"] = True
            return frame

        self.exchange.side_effect = exchange
        with ThreadPoolExecutor(2) as games:
            first, second = (games.submit(self.dispatch, probe) for probe in ("first", "second"))
            with self.assertRaises(play_process.MissingReport):
                first.result()
            self.assertEqual(second.result()[1]["probe"], "second")
        self.assertEqual(len({call.args[0] for call in self.exchange.call_args_list}), 2)
        self.assertEqual(self.exchange.call_count, 2)
        self.assertFalse(pool._workers)

    def test_a_mixed_preparation_cannot_authorize_a_fresh_process(self):
        self.exchange.return_value = {"seq": 1, "retire": True, "retry_fresh": True, "prepared": True}
        with self.assertRaises(play_process.MissingReport):
            self.dispatch("studio", studio=True)
        self.exchange.assert_called_once()
        self.assertFalse(pool._workers)

    def test_after_start_a_control_message_cannot_confirm_or_replay_the_game(self):
        for control in ("retry_fresh", "prepared"):
            self.exchange.reset_mock()
            self.exchange.side_effect = [{"seq": 1, "prepared": True},
                                         {"seq": 1, "retire": True, "result": {"ok": True}, control: True}]
            with self.subTest(control=control), self.assertRaises(play_process.MissingReport):
                self.dispatch("studio", studio=True)
            self.assertEqual(self.exchange.call_count, 2)
            self.assertEqual(json.loads(self.exchange.call_args.args[2]), {"start": 1})
            self.assertFalse(pool._workers)
