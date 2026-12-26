import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from studioworkflow import performance


class PerformanceScenarioTests(unittest.TestCase):
    def setUp(self):
        root = Path.cwd() / "workspace"
        self.game = SimpleNamespace(root=root, state=root / ".studio-workflow")

    def prepare(self, **options):
        return performance.prepare(self.game, {"file": "demo.rbxl", "perf": True, **options})

    def test_script_root_uses_the_workspace_path_and_distinguishes_other_trees(self):
        plan = self.prepare(script_root="studio/demo/Files")
        absolute = self.game.root / "studio" / "demo" / "Files"
        for path in (r"studio\demo\Files", str(absolute)):
            with self.subTest(path=path):
                self.assertEqual(self.prepare(script_root=path).scenario, plan.scenario)
        baseline = {"baseline": "perf-" + "a" * 32}
        with mock.patch.object(performance, "_load", return_value={"scenario": plan.scenario}):
            for options in ({}, {"script_root": "studio/other/Files"}):
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, "perf.baseline"):
                    self.prepare(perf=baseline, **options)

    def test_create_folders_changes_the_scenario_only_when_enabled(self):
        for options in ({"script_root": "studio/demo/Files"}, {"local_scripts": True}):
            with self.subTest(options=options):
                default = self.prepare(**options).scenario
                self.assertEqual(self.prepare(create_folders=False, **options).scenario, default)
                self.assertNotEqual(self.prepare(create_folders=True, **options).scenario, default)
