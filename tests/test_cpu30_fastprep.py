"""A Play plan can reuse structural checks while each case keeps its own constraints."""

import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import mcp, play_plan, play_preflight, playtest


class PlayPreparationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "sample.rbxl").touch()

    def plan(self, defaults, cases):
        document = {"defaults": {"file": "sample.rbxl", **defaults}, "cases": cases}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(document))):
            return play_plan.execute(SimpleNamespace(root=self.root, plan="-", run=False))

    def test_nonadjacent_defaults_reuse_step_checks_but_reinspect_files(self):
        defaults = {"mode": "check", "players": 2,
                    "steps": [{"fire": "Choose", "args": [{"color": "blue"}], "as": 2, "times": 3}]}
        cases = [{"name": "desktop", "device": "pc"},
                 {"name": "override", "steps": [{"wait": -1}]},
                 {"name": "mobile", "device": "phone"},
                 {"name": "solo", "players": 1},
                 {"name": "missing", "file": "missing.rbxl"}]
        with mock.patch.object(play_preflight, "_step", wraps=play_preflight._step) as step, \
                mock.patch.object(playtest, "_replication_file", wraps=playtest._replication_file) as inspect:
            result = self.plan(defaults, cases)
        self.assertEqual(step.call_count, 3)
        self.assertEqual(inspect.call_count, 3)
        rows = result["cases"]
        self.assertEqual([r["status"] for r in rows], ["planned", "invalid", "planned", "invalid", "invalid"])
        self.assertIn("step 1 wait", rows[1]["error"])
        self.assertIn("step 1 as", rows[3]["error"])
        self.assertIn("local place file", rows[4]["error"])

    def test_shared_captures_still_depend_on_mode_and_viewport(self):
        defaults = {"steps": [{"capture": {"focus": "Model", "region": [700, 0, 1, 1]}}]}
        cases = [{"name": "desktop", "device": "pc"}, {"name": "mobile", "device": "phone portrait"},
                 {"name": "gameplay", "mode": "play"}, {"name": "offline", "mode": "check"}]
        result = self.plan(defaults, cases)
        self.assertEqual([g["requirements"]["mode"] for g in result["groups"]], ["edit", "play"])
        self.assertIn("capture.region", result["cases"][1]["error"])
        self.assertIn("mode=check", result["cases"][3]["error"])

    def test_mcp_normalizes_once_for_both_ordinary_and_visual_preflight(self):
        game = SimpleNamespace(root=self.root)
        for step, captures in (({"wait": 0}, 0), ({"capture": True, "times": 2}, 2)):
            request = {"file": "sample.rbxl", "steps": [step], "validate_only": True}
            with self.subTest(step=step), mock.patch.object(mcp, "play_arguments", wraps=mcp.play_arguments) as parse:
                report = mcp.tool_play_test(game, request)
                parse.assert_called_once_with(request)
                self.assertEqual(report["captures"], captures)

    def test_raw_requests_cannot_supply_internal_validation_results(self):
        game = SimpleNamespace(root=self.root)
        for field, value in (("visual", False), ("step_cache", {})):
            with self.subTest(field=field), self.assertRaisesRegex(mcp.ToolError, "Unsupported play_test field"):
                mcp.tool_play_test(game, {"file": "sample.rbxl", "validate_only": True, field: value})
        with self.assertRaisesRegex(ValueError, "unknown field 'abc'"):
            play_preflight.check({"steps": [{"wait": 0, "xyz": 1, "abc": 2}]})
