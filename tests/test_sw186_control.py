from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import __main__ as cli, config, play_budget


class PlayControlTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "first"
        self.other = base / "second"
        self.machine = base / "machine"
        for path in (self.root, self.other, self.machine):
            path.mkdir()
        self.enterContext(mock.patch.object(play_budget, "directory", return_value=self.machine))

    def control(self, *options, root=None):
        return cli.execute(cli.parser().parse_args(["play-control", "--root", str(root or self.root), *options]))

    def test_pause_and_resume_require_confirmation_and_affect_both_projects(self):
        for action, paused in (("pause", True), ("resume", False)):
            self.assertTrue(self.control("--action", action)["dry_run"])
            self.assertEqual(self.control()["paused"], not paused)
            self.control("--action", action, "--confirm")
            self.assertEqual(self.control("--action", "status", root=self.other)["paused"], paused)

    def test_limit_is_shared_and_a_zero_budget_belongs_to_one_project(self):
        options = ("--action", "configure", "--limit", "1", "--task", "shop-ui", "--budget", "0")
        before = self.control()
        preview = self.control(*options)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["remaining"], 0)
        unchanged = self.control()
        self.assertEqual(unchanged["limit"], before["limit"])
        self.assertNotIn("shop-ui", unchanged["tasks"])
        self.control(*options, "--confirm")
        self.assertEqual(self.control()["tasks"]["shop-ui"]["budget"], 0)
        other = self.control(root=self.other)
        self.assertEqual(other["limit"], 1)
        self.assertNotIn("shop-ui", other["tasks"])
        reset = ("--action", "reset", "--task", "shop-ui")
        self.assertTrue(self.control(*reset)["dry_run"])
        self.assertIn("shop-ui", self.control()["tasks"])
        self.control(*reset, "--confirm")
        status = self.control()
        self.assertNotIn("shop-ui", status["tasks"])
        self.assertEqual(status["limit"], 1)

    def test_unqualified_reset_only_removes_this_projects_budgets(self):
        for root, task in ((self.root, "a"), (self.root, "b"), (self.other, "a")):
            self.control("--action", "configure", "--task", task, "--budget", "3", "--confirm", root=root)
        selected = self.control("--task", "a")
        self.assertEqual(set(selected["tasks"]), {"a"})
        self.assertEqual(selected["remaining"], 3)
        self.control("--action", "reset", "--confirm")
        self.assertEqual(self.control()["tasks"], {})
        self.assertEqual(set(self.control(root=self.other)["tasks"]), {"a"})

    def test_copies_share_usage_by_place_ids_even_after_reconfiguring(self):
        for root, ids in ((self.root, (1, 2)), (self.other, (2, 1))):
            places = {"lobby": {"place_id": ids[0]}, "arena": {"place_id": ids[1]}}
            (root / config.CONFIG_NAME).write_text(json.dumps({"places": places}), encoding="utf-8")
        configure = ("--action", "configure", "--task", "shop", "--confirm", "--budget")
        self.control(*configure, "1")
        play_budget.consume(self.root, "shop")
        self.assertEqual(self.control("--task", "shop", root=self.other)["remaining"], 0)
        self.control(*configure, "3", root=self.other)
        self.assertEqual(self.control("--task", "shop")["remaining"], 2)

    def test_malformed_policy_is_never_overwritten_by_a_confirmed_change(self):
        policy = self.machine / "policy.json"
        partial = b'{"paused":true,"limit":'
        policy.write_bytes(partial)
        with self.assertRaises(ValueError):
            self.control("--action", "resume", "--confirm")
        self.assertEqual(policy.read_bytes(), partial)

    def test_bad_combinations_and_ranges_cannot_apply_a_partial_change(self):
        before = self.control()
        for options in (("--action", "pause", "--limit", "1"),
                        ("--action", "configure", "--limit", "17"),
                        ("--action", "configure", "--budget", "1"),
                        ("--action", "configure", "--limit", "1", "--task", "../bad", "--budget", "1"),
                        ("--action", "configure", "--limit", "1", "--task", "shop", "--budget", "-1")):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.control(*options, "--confirm")
        after = self.control()
        for field in ("paused", "limit", "tasks"):
            self.assertEqual(after[field], before[field])

    def test_parser_rejects_unknown_actions_abbreviated_confirmation_and_non_integer_limits(self):
        for options in (("--action", "stop"), ("--action", "pause", "--conf"),
                        ("--action", "configure", "--limit", "1.5")):
            with self.subTest(options=options), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                self.control(*options)
            self.assertEqual(error.exception.code, 2)
