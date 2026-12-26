from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import __main__ as cli, mcp, play_plan


class PlayPlanTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / "sample.rbxl").touch()
        self.defaults = {"mode": "check", "file": "sample.rbxl"}
        self.command = ["play-plan", "--root", str(self.root)]
        self.parser = cli.parser()
        self.start = self.enterContext(mock.patch.object(mcp, "start_kiu_play"))
        self.start.return_value.wait.return_value = True
        self.start.return_value.error = None
        self.start.return_value.result = {"ok": True}

    def plan(self, document, *options):
        args = self.parser.parse_args([*self.command, "-", *options])
        with mock.patch("sys.stdin", io.StringIO(json.dumps(document))):
            return cli.execute(args)

    def test_default_groups_nonadjacent_cases_without_launching(self):
        document = {"defaults": {**self.defaults, "device": "pc"}, "cases": [
            {"name": "first", "steps": [{"wait": 1}]},
            {"name": "mobile", "device": "phone"},
            {"name": "second", "steps": [{"wait": 2}]},
            {"name": "interactive", "mode": "play"},
        ]}
        path = self.root / "my plan.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        result = cli.execute(self.parser.parse_args([*self.command, str(path)]))
        self.assertTrue(result["ok"])
        self.assertTrue(result["dry_run"])
        self.assertEqual([g["cases"] for g in result["groups"]], [["first", "second"], ["mobile"], ["interactive"]])
        self.assertEqual(result["groups"][0]["requirements"]["device"], "pc")
        self.assertEqual([row["runnable"] for row in result["cases"]], [True, True, True, False])
        self.assertEqual([row["status"] for row in result["cases"]], ["planned"] * 4)
        self.start.assert_not_called()
        self.assertFalse((self.root / ".studio-workflow").exists())

    def test_long_selections_are_summarized_once_and_distinct_paths_stay_separate(self):
        groups, summaries = {}, {}
        source = {"local_scripts": [f"Workspace/File{i}.luau" for i in range(500)]}
        for name in ("first", "second"):
            play_plan._group(groups, name, source, "check", summaries)
        changed = {"local_scripts": [*source["local_scripts"], "Workspace/Other.luau"]}
        play_plan._group(groups, "changed", changed, "check", summaries)
        self.assertEqual([g["cases"] for g in groups.values()], [["first", "second"], ["changed"]])
        self.assertEqual(len(summaries), 2)
        self.assertNotIn("File499", json.dumps(list(groups.values())))

    def test_grouping_never_reorders_or_merges_jobs(self):
        events = []

        def launch(game, request):
            self.assertEqual(game.root, self.root)
            self.assertNotIn("name", request)
            self.assertEqual(request["report"], "verdict")
            seconds = request["steps"][0]["wait"]
            events.append(("start", seconds))
            job = mock.Mock(error=None, result={"ok": True, "elapsed_ms": seconds})
            job.wait.side_effect = lambda timeout: events.append(("wait", seconds)) or True
            return job

        self.start.side_effect = launch
        cases = [{"name": str(n), "steps": [{"wait": n}], "device": device}
                 for n, device in enumerate(("pc", "phone", "pc"), 1)]
        result = self.plan({"defaults": self.defaults, "cases": cases}, "--run")
        self.assertTrue(result["ok"])
        self.assertFalse(result["dry_run"])
        self.assertEqual(events, [(event, n) for n in (1, 2, 3) for event in ("start", "wait")])
        self.assertEqual([row["verdict"]["elapsed_ms"] for row in result["cases"]], [1, 2, 3])

    def test_skips_implicit_play_explicit_play_and_remote_check(self):
        cases = [{"name": "implicit", "file": "sample.rbxl"},
                 {"name": "play", "file": "sample.rbxl", "mode": "play"},
                 {"name": "remote", "source": "live", "mode": "check", "place": "lobby"},
                 {"name": "offline", **self.defaults}]
        with mock.patch.object(mcp, "read_config", return_value={"places": {"lobby": {"place_id": 1}}}):
            result = self.plan({"cases": cases}, "--run")
        self.assertFalse(result["ok"])
        self.assertEqual([row["status"] for row in result["cases"]], ["skipped"] * 3 + ["passed"])
        self.assertTrue(all(row["reason"] for row in result["cases"][:3]))
        self.start.assert_called_once()
        request = self.start.call_args.args[1]
        self.assertEqual((request["file"], request["mode"]), ("sample.rbxl", "check"))

    def test_invalid_later_cases_prevent_all_launches_and_set_exit_status(self):
        document = {"defaults": self.defaults, "cases": [
            {"name": "ready"}, {"name": "bad step", "steps": [{"wait": -1}]},
            {"name": "missing", "file": "absent.rbxl"}, {"name": "typo", "stepps": []},
        ]}
        stdout, stderr = io.StringIO(), io.StringIO()
        stdin = io.StringIO(json.dumps(document))
        with mock.patch("sys.stdin", stdin), redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main([*self.command, "-", "--run"])
        self.assertEqual((code, stderr.getvalue()), (1, ""))
        result = json.loads(stdout.getvalue())
        self.assertFalse(result["ok"])
        self.assertEqual([row["status"] for row in result["cases"]], ["skipped"] + ["invalid"] * 3)
        self.assertTrue(all(row["error"] for row in result["cases"][1:]))
        self.start.assert_not_called()

    def test_failure_or_job_error_stops_remaining_cases_without_retry(self):
        document = {"defaults": self.defaults, "cases": [{"name": "first"}, {"name": "later"}]}
        for verdict, error in (({"ok": False}, None), ({"ok": 1}, None), (None, RuntimeError("worker failed")),
                               (None, None)):
            with self.subTest(verdict=verdict, error=error):
                self.start.reset_mock()
                self.start.return_value.error = error
                self.start.return_value.result = verdict
                result = self.plan(document, "--run")
                self.assertFalse(result["ok"])
                self.assertEqual([row["status"] for row in result["cases"]], ["failed", "skipped"])
                self.assertTrue(result["cases"][1]["reason"])
                self.start.assert_called_once()

    def test_interrupt_cancels_only_the_active_job(self):
        job = self.start.return_value
        job.wait.side_effect = [KeyboardInterrupt, True]
        with self.assertRaises(KeyboardInterrupt):
            self.plan({"defaults": self.defaults, "cases": [{"name": "first"}, {"name": "later"}]}, "--run")
        self.start.assert_called_once()
        job.cancel.assert_called_once_with()

    def test_rejects_polling_and_run_controls_inside_cases(self):
        controls = {"run_id": "last", "cancel": False, "report_offset": 0, "wait": 0, "validate_only": False}
        cases = [{"name": key, key: value} for key, value in controls.items()]
        result = self.plan({"defaults": self.defaults, "cases": cases}, "--run")
        self.assertEqual([row["status"] for row in result["cases"]], ["invalid"] * len(cases))
        self.start.assert_not_called()

    def test_rejects_ambiguous_or_unbounded_documents(self):
        one = {"name": "one"}
        documents = [[], {}, {"cases": []}, {"cases": [one], "run": True},
                     {"cases": [one], "defaults": one}, {"cases": [one, one]},
                     {"cases": [{"name": str(n)} for n in range(129)]}]
        invalid_cases = (None, {}, {"name": " "}, {"name": "a\nb"}, {"name": "x" * 97})
        documents.extend({"cases": [case]} for case in invalid_cases)
        for index, document in enumerate(documents):
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.plan(document, "--run")
        self.start.assert_not_called()
