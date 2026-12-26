from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import mcp, play_brief, play_pool, playtest


class AnswerCostTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.object(mcp, "PLAY_TOPICS", set()))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))

    def job(self, key, report):
        done = threading.Event()
        done.set()
        job = SimpleNamespace(cancelled=False, abandoned=False, done=done, ended=time.monotonic(),
                              error=None, result=report, report_json=None, root=Path("sample"), isolated=False)
        mcp.PLAYS[key] = job
        return job

    def test_unrelated_answers_do_not_wait_for_json_or_consume_each_other(self):
        first = self.job("one", {"ok": True, "output": ["x" * 70000]})
        second = self.job("two", {"ok": True})
        started, resume = threading.Event(), threading.Event()
        encode = mcp.compact_json

        def stall(value):
            if value is first.result:
                started.set()
                self.assertTrue(resume.wait(10))
            return encode(value)

        with mock.patch.object(mcp, "compact_json", stall), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(mcp.play_answer, "one", first, 0, True)
            try:
                self.assertTrue(started.wait(5))
                other = pool.submit(mcp.play_answer, "two", second, 0, True)
                self.assertEqual(other.result(5), {"ok": True})
                first.root = first.root.resolve()
                with self.assertRaisesRegex(mcp.ToolError, "exact run_id"):
                    mcp.select_play(SimpleNamespace(root=first.root), {"run_id": "last", "cancel": True})
            finally:
                resume.set()
            self.assertTrue(pending.result(5)["truncated"])
        self.assertEqual(list(mcp.PLAYS), ["one"])
        with self.assertRaises(mcp.ToolError):
            mcp.play_answer("two", second, 0, True)

    def test_small_report_length_is_reused_and_repeated_advice_preserves_full_size(self):
        item = "One limitation"
        report = {"ok": True, "not_covered": [item]}
        job = self.job("one", report)
        with mock.patch.object(play_brief, "brief", wraps=play_brief.brief) as shorten:
            self.assertEqual(mcp.play_answer("one", job, 0, False), report)
            self.assertEqual(shorten.call_args.kwargs["size"], len(mcp.compact_json(report)))
            again = self.job("two", dict(report))
            mcp.play_answer("two", again, 0, False)
            self.assertEqual(shorten.call_args.kwargs["size"], len(mcp.compact_json(report)))
            self.assertEqual(shorten.call_args.kwargs["original_limits"], [item])

    def test_job_dispatch_does_not_reparse_its_own_json_or_retain_the_payload(self):
        request = {"file": "test.rbxl", "probe": 'return "ç"'}
        job = object.__new__(playtest.Job)
        job.request = request
        with mock.patch.object(play_pool, "run", return_value=(0, {"ok": True}, "")) as run:
            with mock.patch.object(json, "loads", side_effect=AssertionError("redundant decode")):
                playtest._invoke(job, ["play_test"], request, 5, {})
            self.assertEqual(json.loads(run.call_args.args[3]), request)
            self.assertFalse(hasattr(job, "_wire"))
            run.side_effect = RuntimeError("interrupted")
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                playtest._invoke(job, ["play_test"], request, 5, {})
            self.assertFalse(hasattr(job, "_wire"))

    def test_private_guest_wraps_the_original_serialized_payload(self):
        request = {"file": "á.rbxl", "mode": "check", "steps": [{"run": 'print("}\\n")'}]}
        text = json.dumps(request)
        with mock.patch.object(json, "dumps", side_effect=AssertionError("redundant encode")):
            wrapped = playtest._private_guest(request, text)
        self.assertEqual(json.loads(wrapped), {"private_guest_v1": request})
