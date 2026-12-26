from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import mcp


class RunArgumentsTests(unittest.TestCase):
    def test_invalid_run_options_never_reach_the_cli(self):
        game = SimpleNamespace(root=Path.cwd(), cli=mock.Mock())
        for fields in ({"args": False}, {"args": {}}, {"args": ""}, {"code": 1}, {"code": ["return 1"]},
                       {"script": ""}, {"code": None, "script": 1}, {"timeout": True}, {"timeout": 1.5}):
            with self.subTest(fields=fields), self.assertRaises(mcp.ToolError):
                mcp.tool_rbxl_query(game, {"file": "test.rbxl", "action": "run", "code": "return 1", **fields})
        game.cli.assert_not_called()


class PlayPollTests(unittest.TestCase):
    def setUp(self):
        self.game = SimpleNamespace(root=Path.cwd().resolve(), config={"play_test": {"play_wait_seconds": 3}})
        self.catalog = mock.Mock(spec=mcp.Catalog)
        self.catalog.route.return_value = self.game, None
        self.job = SimpleNamespace(done=threading.Event(), cancelled=False, elapsed=lambda: 0, seed_only=False)
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.dict(mcp.PLAY_STARTING, clear=True))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.object(mcp, "start_kiu_play", return_value=self.job))
        reply = mcp.tool_play_test(self.game, {"file": "test.rbxl", "wait": 0})
        self.run_id = reply["run_id"]

    def test_catalog_polls_keep_the_workspace_wait_unless_overridden(self):
        with mock.patch.object(mcp, "wait_for_play", return_value=False) as waiting:
            mcp.tool_play_test(self.catalog, {"run_id": self.run_id})
            waiting.assert_called_once_with(self.job, 3)
            mcp.tool_play_test(self.catalog, {"run_id": self.run_id, "wait": 0})
            waiting.assert_called_with(self.job, 0)

    def test_exact_id_does_not_bypass_catalog_alias_checks(self):
        self.game.place = mock.Mock(side_effect=mcp.ToolError("Unknown place"))
        self.catalog.route.return_value = self.game, "missing"
        with self.assertRaisesRegex(mcp.ToolError, "Unknown place"):
            mcp.tool_play_test(self.catalog, {"run_id": self.run_id, "place": "demo/missing", "cancel": True})
        self.assertIn(self.run_id, mcp.PLAYS)

    def test_seed_pages_need_the_exact_id_and_play_cannot_cancel_seeding(self):
        job = self.job
        job.seed_only = True
        for selector in ("last", self.run_id):
            for cancel in (True, False):
                with self.subTest(selector=selector, cancel=cancel), self.assertRaises(mcp.ToolError):
                    mcp.tool_play_test(self.game, {"run_id": selector, "wait": 0, "cancel": cancel})
        job.done.set()
        job.ended = time.monotonic()
        job.abandoned = False
        job.error = None
        job.report_json = '{"ok":true}'
        with self.assertRaises(mcp.ToolError):
            mcp.tool_play_test(self.game, {"run_id": "last", "report_offset": 0})
        page = mcp.tool_play_test(self.game, {"run_id": self.run_id, "report_offset": 0})
        self.assertEqual(page["report_json"], job.report_json)
