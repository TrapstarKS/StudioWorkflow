from contextlib import nullcontext
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import mcp, play_queue, play_retention, playtest


class CaptureAdmissionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "sample.rbxl").touch()
        self.game = SimpleNamespace(root=root, state=root / ".studio-workflow", config={})
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.dict(mcp.PLAY_STARTING, clear=True))
        self.enterContext(mock.patch.object(mcp, "PLAY_TOPICS", set()))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=root / "absent"))
        self.enterContext(mock.patch.object(playtest.threading, "Thread"))
        self.reserve = self.enterContext(mock.patch.object(play_queue, "reserve", return_value=nullcontext()))
        self.cleanup = self.enterContext(mock.patch.object(play_retention, "start"))
        self.host = self.enterContext(mock.patch.object(playtest, "play_test"))

    def launch(self, steps):
        reply = mcp.tool_play_test(self.game, {"file": "sample.rbxl", "mode": "play", "steps": steps,
                                               "queue_wait": 2, "wait": 0})
        self.assertTrue(reply["running"])
        self.assertFalse(self.game.state.exists())
        self.cleanup.assert_not_called()
        return reply, mcp.PLAYS[reply["run_id"]]

    def test_direct_jobs_cannot_defer_capture_setup_without_a_host_area(self):
        for shot in ({"video": True}, {"compare": {"run": "run-abc12345", "frame": 1}}):
            request = {"file": str(self.game.root / "sample.rbxl"), "mode": "play", "steps": [{"capture": shot}]}
            with self.subTest(shot=shot), self.assertRaisesRegex(ValueError, "host-created capture_dir"):
                playtest.Job(request, workspace=self.game.root)

    def test_refusal_skips_the_run_folder_and_cleanup(self):
        self.reserve.side_effect = TimeoutError("paused")
        with mock.patch.object(playtest.CaptureArea, "new_run") as new_run:
            reply, job = self.launch([{"capture": {"video": True, "fps": 30}, "times": 30}])
            self.assertEqual(reply["video"], {"requested_frames": 30, "requested_fps": 30,
                                              "game_seconds": 1, "png_files": 0})
            job.work()
            new_run.assert_not_called()
        self.reserve.assert_called_once_with(job)
        self.cleanup.assert_not_called()
        self.host.assert_not_called()
        self.assertFalse(self.game.state.exists())
        with self.assertRaisesRegex(mcp.ToolError, "paused"):
            mcp.tool_play_test(self.game, {"run_id": reply["run_id"], "wait": 0})

    def test_admission_switches_the_pending_video_to_its_own_run_folder(self):
        reply, job = self.launch([{"capture": True}, {"capture": {"video": True, "fps": 30}, "times": 30}])
        pending = {"requested_frames": 30, "requested_fps": 30, "game_seconds": 1,
                   "requested_png_files": 31, "png_files": 0, "video_png_files": 0}
        self.assertEqual(reply["video"], pending)
        poll = {"run_id": reply["run_id"], "wait": 0}

        def render(request, job):
            folder = Path(request["capture_dir"])
            self.assertEqual(folder, job.captures.run)
            self.assertEqual(folder.parent, self.game.state / "captures")
            (folder / "frame-001.png").touch()
            (folder / "frame-002.png").touch()
            progress = mcp.tool_play_test(self.game, poll)
            self.assertEqual(progress["video"], dict(pending, png_files=2, video_png_files=1))
            return {"ok": True}

        self.host.side_effect = render
        job.work()
        self.assertIsNone(job.error)
        self.reserve.assert_called_once_with(job)
        self.cleanup.assert_called_once_with(self.game.root)
        self.host.assert_called_once()
        self.assertTrue(mcp.tool_play_test(self.game, poll)["ok"])
        self.assertNotIn(reply["run_id"], mcp.PLAYS)


class CatalogSeedTests(unittest.TestCase):
    def test_last_cannot_read_or_cancel_a_seed_through_an_ambiguous_or_missing_alias(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        catalog = mcp.Catalog(root)
        self.addCleanup(catalog.close)
        projects = {name: {"root": str(root / name)} for name in ("one", "two")}
        for name in projects:
            (root / name).mkdir()
        catalog.projects.read = lambda: projects
        configs = {"one": {"places": {"two": {"place_id": 1}}}, "two": {"places": {"main": {"place_id": 2}}}}
        configs["one"]["play_test"] = {"play_wait_seconds": 2}
        self.enterContext(mock.patch.object(mcp, "read_config", side_effect=lambda path: configs[path.name]))
        self.enterContext(mock.patch.object(mcp.mcp_bridge, "AUTO_START", False))
        self.enterContext(mock.patch.object(mcp, "CALLS", mcp.Calls()))
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.dict(mcp.PLAY_STARTING, clear=True))
        self.enterContext(mock.patch.object(playtest.threading, "Thread"))
        self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=root / "absent"))
        (root / "one" / "sample.rbxl").touch()
        start = {"place": "one/two", "file": "sample.rbxl", "asset_auth": "studio", "wait": 0}
        run_id = mcp.call_tool(catalog, "seed_assets", start)["run_id"]
        poll = {"run_id": "last", "wait": 0}
        for place in ("two", "one/missing"):
            for cancel in (False, True):
                with self.subTest(place=place, cancel=cancel), self.assertRaises(mcp.ToolError):
                    mcp.call_tool(catalog, "seed_assets", dict(poll, place=place, cancel=cancel))
        self.assertFalse(mcp.PLAYS[run_id].cancelled)
        valid = mcp.call_tool(catalog, "seed_assets", dict(poll, place="one/two"))
        self.assertEqual(valid["run_id"], run_id)
        with mock.patch.object(mcp, "wait_for_play", return_value=False) as waiting:
            mcp.call_tool(catalog, "seed_assets", {"place": "one/two", "run_id": "last"})
            waiting.assert_called_once_with(mcp.PLAYS[run_id], 2)


class CliPollTests(unittest.TestCase):
    def test_zero_workspace_wait_does_not_spin_or_drop_full_reports(self):
        game = SimpleNamespace(config={"play_test": {"play_wait_seconds": 0}})
        for tool, options in (("play_test", {"report": "full"}), ("seed_assets", {"asset_auth": "studio"})):
            start = {"file": "sample.rbxl", "place": "main", **options}
            poll = {"run_id": "run-1", "place": "main", "wait": 1}
            if tool == "play_test":
                poll["report"] = "full"
            running = {"running": True, "run_id": "run-1"}
            answers = [running, running, {"ok": True}]
            with self.subTest(tool=tool), mock.patch.object(mcp, "call_tool", side_effect=answers) as call:
                self.assertEqual(cli.played(mcp, game, tool, dict(start)), {"ok": True})
                self.assertEqual(call.call_args_list, [mock.call(game, tool, args) for args in (start, poll, poll)])
