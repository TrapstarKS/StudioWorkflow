from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import bridge, config, play_budget, play_queue, supervisor


class PlayBudgetTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "game"
        self.copy = base / "copy"
        self.root.mkdir()
        self.copy.mkdir()
        self.enterContext(mock.patch.object(supervisor, "_private_dir", return_value=base))
        self.policy = play_budget.directory() / "policy.json"

    def settings(self, root, ids, maximum=2):
        places = {f"level{i}": {"place_id": number} for i, number in enumerate(ids)}
        data = {"places": places, "play_test": {"max_project_plays": maximum}}
        (root / config.CONFIG_NAME).write_text(json.dumps(data), encoding="utf-8")

    def configure(self, budget):
        return play_queue.control(self.root, "configure", task="shop", budget=budget, limit=2, confirm=True)

    def reserve(self, root, task="shop"):
        options = {} if task is None else {"task": task}
        return play_queue.reserve(SimpleNamespace(workspace=root, options=options, raise_if_cancelled=lambda: None))

    def test_only_exact_place_sets_share_usage_and_each_copy_retains_its_limit(self):
        self.settings(self.root, [11, 22], maximum=1)
        self.settings(self.copy, [22, 11], maximum=3)
        self.configure(2)
        with self.reserve(self.copy):
            pass
        for root, maximum in ((self.root, 1), (self.copy, 3)):
            status = play_budget.check(root, "shop")
            self.assertEqual(status["remaining"], 1)
            self.assertEqual(status["max_project_plays"], maximum)
        self.settings(self.copy, [11, 33])
        self.assertIsNone(play_budget.check(self.copy, "shop")["remaining"])

    def test_unconfigured_tasks_and_other_roots_do_not_touch_a_spent_budget(self):
        self.configure(0)
        before = self.policy.read_bytes()
        for root, task in ((self.root, None), (self.root, "other"), (self.copy, "shop")):
            with self.reserve(root, task):
                pass
        with self.assertRaisesRegex(ValueError, "exhausted"), self.reserve(self.root / ".." / "game"):
            self.fail("An alias of the same directory must share its budget")
        self.assertEqual(self.policy.read_bytes(), before)

    def test_shrinking_below_usage_then_raising_the_budget_preserves_every_charge(self):
        self.configure(2)
        for _ in range(2):
            with self.reserve(self.root):
                pass
        self.assertEqual(self.configure(1)["remaining"], 0)
        self.assertEqual(self.configure(3)["tasks"]["shop"], {"budget": 3, "used": 2, "remaining": 1})

    def test_failed_atomic_replace_neither_changes_the_policy_nor_admits_a_run(self):
        self.configure(1)
        before = self.policy.read_bytes()
        with mock.patch.object(bridge.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                play_queue.control(self.root, "configure", task="shop", budget=4, limit=1, confirm=True)
            with self.assertRaisesRegex(OSError, "disk full"), self.reserve(self.root):
                self.fail("Admission requires a durable charge")
        self.assertEqual(self.policy.read_bytes(), before)
        self.assertEqual(play_queue.control(self.root, "status")["active"], 0)
        with self.reserve(self.root):
            pass
        self.assertEqual(play_budget.check(self.root, "shop")["remaining"], 0)

    def test_policy_size_limit_applies_to_reads_and_writes_without_truncation(self):
        self.configure(1)
        before = self.policy.read_bytes()
        with mock.patch.object(play_budget, "MAX_POLICY_BYTES", len(before)):
            self.assertEqual(play_budget.check(self.root, "shop")["remaining"], 1)
            with self.assertRaises(ValueError):
                self.configure(10)
            self.assertEqual(self.policy.read_bytes(), before)
            self.policy.write_bytes(before + b" ")
            with self.assertRaises(ValueError):
                play_queue.control(self.root, "reset", confirm=True)
            self.assertEqual(self.policy.read_bytes(), before + b" ")

    def test_bad_workspace_settings_refuse_admission_and_control_before_writing(self):
        self.configure(1)
        before = self.policy.read_bytes()
        for raw in (b"\xff", b"{", b"[]", b'{"places":{}}', b'{"places":{"home":{"place_id":true}}}',
                    b'{"play_test":[]}', b'{"play_test":{"max_project_plays":true}}',
                    b'{"play_test":{"max_project_plays":17}}', b"{}" + b" " * config.MAX_CONFIG):
            with self.subTest(prefix=raw[:60]):
                (self.root / config.CONFIG_NAME).write_bytes(raw)
                with self.assertRaises(ValueError), self.reserve(self.root):
                    self.fail("Bad settings must not fall back to a different project")
                with self.assertRaises(ValueError):
                    self.configure(3)
                self.assertEqual(self.policy.read_bytes(), before)

    def test_invalid_stored_counts_stop_even_unrelated_admission_and_control(self):
        project = self.configure(1)["project"]
        policy = json.loads(self.policy.read_bytes())
        for used in (-1, True, "1", 0.5, play_budget.MAX_BUDGET + 1):
            with self.subTest(used=used):
                policy["projects"][project]["shop"]["used"] = used
                raw = json.dumps(policy).encode()
                self.policy.write_bytes(raw)
                with self.assertRaises(ValueError), self.reserve(self.copy, None):
                    self.fail("A malformed policy must stop admission")
                with self.assertRaises(ValueError):
                    play_queue.control(self.copy, "pause", confirm=True)
                self.assertEqual(self.policy.read_bytes(), raw)

    def test_two_copies_racing_for_the_last_charge_only_admit_one(self):
        self.settings(self.root, [11, 22])
        self.settings(self.copy, [22, 11])
        self.configure(1)
        start = threading.Barrier(2, timeout=5)

        def attempt(root):
            start.wait()
            try:
                with self.reserve(root):
                    return "admitted"
            except ValueError as error:
                self.assertIn("exhausted", str(error))
                return "exhausted"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (self.root, self.copy)))
        self.assertCountEqual(results, ["admitted", "exhausted"])
        self.assertEqual(play_queue.control(self.root, "status")["tasks"]["shop"]["used"], 1)
