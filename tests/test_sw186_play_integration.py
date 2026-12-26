"""MCP adds advice after Job has reduced a Play report to its verdict."""

from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import mcp, play_retention, playtest


class PlayVerdictIntegration(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "sample.rbxl").touch()
        self.game = SimpleNamespace(root=root, state=root / ".studio-workflow", config={})
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.object(mcp, "PLAY_TOPICS", set()))
        self.enterContext(mock.patch.object(play_retention, "start"))
        self.addCleanup(mcp.cancel_plays)

    def play(self, report, **request):
        with mock.patch.object(playtest, "play_test", return_value=report) as native:
            answer = mcp.tool_play_test(self.game, {"file": "sample.rbxl", "report": "verdict", **request})
            native.assert_called_once()
            return answer

    def test_incomplete_studio_capture_keeps_account_and_phases_without_guest_advice(self):
        phases = {"load": 17, "engine": 290, "warmup": 256, "scenario": 1870, "finish": 5}
        report = {"ok": False, "steps_ok": True, "render_incomplete": True, "assets_failed": 29,
                  "visual": {"captures": [{"path": "frame-001.png", "complete": False}]},
                  "time": {"phases_ms": phases}}
        request = {"mode": "play", "steps": [{"capture": True}]}
        studio = self.play(dict(report, asset_auth="studio", worker_fallback="studio worker unsupported"),
                           asset_auth="studio", **request)
        self.assertFalse(studio["ok"])
        self.assertEqual(studio["worker_fallback"], "studio worker unsupported")
        self.assertEqual(studio["time"]["phases_ms"], phases)
        self.assertEqual(studio["assets_failed"], 29)
        self.assertIn(mcp.PICTURE_ONLY_HINT, studio["hints"])
        self.assertNotIn(mcp.ASSET_GUEST_HINT, studio["hints"])
        guest = self.play(dict(report, place_cache_hit=True), **request)
        self.assertIn(mcp.ASSET_GUEST_HINT, guest["hints"])
        self.assertTrue(guest["place_cache_hit"])
        self.assertNotIn("worker_fallback", guest)

    def test_reused_check_is_distinguishable_from_a_new_play_in_a_warm_worker(self):
        clean = {"ok": True, "place_cache_hit": True, "mode": "check", "time": {"real": 0.77}}
        reused = self.play(dict(clean, reused=True), mode="check")
        self.assertTrue(reused["reused"])
        self.assertNotIn("phases_ms", reused.get("time", {}))
        fresh = self.play(clean, mode="check", force=True)
        self.assertTrue(fresh["place_cache_hit"])
        self.assertFalse(fresh.get("reused"))
