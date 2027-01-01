"""The two Play protocols share a pool, but each start and reply belongs to one job."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_pool as pool, play_process, playtest


class NativeReports(unittest.TestCase):
    def test_ambiguous_json_cannot_override_a_failure(self):
        for report in ('{"ok":false,"ok":true}', '{"ok":true,"probe":{"value":1,"value":2}}',
                       '{"ok":true,"score":NaN}', '{"ok":true,"score":1e999}'):
            wire = ('{"seq":1,"retire":true,"result":' + report + '}\n').encode()
            with self.subTest(worker=report), self.assertRaises(ValueError):
                pool._line(SimpleNamespace(stdout=io.BytesIO(wire)), len(wire))
            job = SimpleNamespace(run=mock.Mock(return_value=(0, report, "")))
            with self.subTest(dedicated=report), self.assertRaises(play_process.MissingReport):
                playtest._invoke(job, ["play_test"], {}, 10, {})
            job.run.assert_called_once()

    def test_duplicate_preparation_fields_neither_start_nor_resubmit_the_job(self):
        wire = b'{"seq":0,"seq":1,"retire":true,"retry_fresh":true}\n'
        process = SimpleNamespace(stdin=io.BytesIO(), stdout=io.BytesIO(wire), stderr=None, returncode=0, poll=lambda: None)
        key = SimpleNamespace(workspace=("here",), studio=True, binary=("play_test",))
        worker = pool._Worker(key)
        worker.process = process
        job = SimpleNamespace(workspace="here", lock=threading.Lock(), _io_ready=threading.Event(),
                              raise_if_cancelled=mock.Mock())
        request = {"file": "place.rbxl", "asset_auth": "studio"}
        with mock.patch.object(pool, "_key", return_value=key), mock.patch.object(pool, "_workers", [worker]), \
                mock.patch.object(pool, "_take", return_value=worker), self.assertRaises(play_process.MissingReport):
            pool.run(job, ["play_test", "--asset-auth", "studio"], request, json.dumps(request),
                     time.monotonic() + 10, {"TMPDIR": "tmp"})
        self.assertTrue(process.stdin.closed)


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

    def test_a_report_cannot_claim_both_an_error_and_success(self):
        for report in ({"ok": True, "error": ""}, {"ok": True, "error": "broken"},
                       {"ok": True, "error": False}, {"ok": 1, "error": "broken"}, {"error": "  "}):
            for studio in (True, False):
                self.exchange.reset_mock()
                self.exchange.return_value = {"seq": 1, "retire": True, "result": report}
                with self.subTest(studio=studio, report=report), self.assertRaises(play_process.MissingReport):
                    self.dispatch("game", studio=studio)
                self.exchange.assert_called_once()
                self.assertFalse(pool._workers)

    def test_after_start_a_control_message_cannot_confirm_or_replay_the_game(self):
        for control in ("retry_fresh", "prepared", "start", "serve"):
            self.exchange.reset_mock()
            self.exchange.side_effect = [{"seq": 1, "prepared": True},
                                         {"seq": 1, "retire": True, "result": {"ok": True}, control: True}]
            with self.subTest(control=control), self.assertRaises(play_process.MissingReport):
                self.dispatch("studio", studio=True)
            self.assertEqual(self.exchange.call_count, 2)
            self.assertEqual(json.loads(self.exchange.call_args.args[2]), {"start": 1})
            self.assertFalse(pool._workers)
