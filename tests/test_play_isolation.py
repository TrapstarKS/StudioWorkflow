"""Disposable workspaces and mocked Play processes only."""

import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import mcp, packages, performance, play_inputs, play_process, playtest, studio


def complete(**fields):
    return subprocess.CompletedProcess([], 0, json.dumps({"ok": True, **fields}), "")


def authorized(**fields):
    return complete(**{
        "asset_auth": "studio",
        "asset_access": {"scope": "saved_static", "authorized": 2, "downloaded": 1, "cache_hits": 1, "bytes": 80},
        "player": {"from": "default", "name": "Player1", "user_id": -1},
        **fields,
    })


class PlayIsolationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.place = self.root / "área.rbxl"
        self.place.write_bytes(b"fixture")
        self.request = {"file": str(self.place)}
        self.binary = self.root / "play_test"
        self.enterContext(mock.patch.object(playtest, "play_binary", return_value=self.binary))
        self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=self.binary))
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "USERPROFILE": str(self.root), "LOCALAPPDATA": str(self.root),
            "ROBLOX_COOKIE": "fixture", "OPEN_CLOUD_KEY": "fixture", "API_TOKEN": "fixture",
            "KIUSTUDIO_WEB_PROFILE_ID": "fixture", "KIU_REAL_STORES": "1", "HTTP_PROXY": "fixture"}))
        self.run = self.enterContext(mock.patch.object(play_process, "run", return_value=complete()))

    def test_ordinary_play_has_no_account_or_inherited_secrets(self):
        self.assertEqual(playtest.play_test(self.request), {"ok": True})
        self.assertEqual(self.run.call_args.args[0], [str(self.binary)])
        env = self.run.call_args.kwargs["env"]
        self.assertEqual(env["HOME"], env["TMPDIR"])
        self.assertEqual(env["LOCALAPPDATA"], env["TMPDIR"])
        self.assertNotIn("fixture", env.values())
        self.assertNotIn("KIU_REAL_STORES", env)
        self.assertNotIn("asset_auth", json.loads(self.run.call_args.kwargs["input"]))

    def test_asset_mode_is_strict_and_precedes_preparation(self):
        prepare = mock.Mock()
        invalid = [{"asset_auth": bad} for bad in (None, 0, True, False, {}, [], "", "Studio", "studio ")]
        invalid += [dict(asset_auth="studio", **bad) for bad in (
            {"seed": [{}]}, {"allow_http": True}, {"allow_http": 0}, {"cookie": "fixture"},
            {"seed_from_real": True}, {"replication": {}}, {"user": True}, {"user": 1.5}, {"user": " "},
            {"user": "not a username"}, {"user": 2**63}, {"players": [None, {}]})]
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                playtest.Job(dict(self.request, **fields), prepare=prepare)
            with self.assertRaises(ValueError):
                playtest.play_test(dict(self.request, **fields))
        self.run.assert_not_called()
        prepare.assert_not_called()

    def test_cli_runs_without_workspace_or_session_and_distinguishes_asset_failures(self):
        self.run.return_value = authorized(player={"from": "user", "name": "Player2", "user_id": -2},
                                           assets_failed=1)
        output = io.StringIO()
        with mock.patch.object(mcp.Game, "live", side_effect=AssertionError), contextlib.redirect_stdout(output):
            code = cli.main(["play-test", "--root", str(self.root), "--file", self.place.name,
                             "--asset-auth", "studio", "--user", "-2"])
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["player"]["user_id"], -2)
        self.assertIn("asset_access", report["asset_note"])
        self.assertEqual(self.run.call_args.args[0], [str(self.binary), "--asset-auth", "studio"])
        sent = json.loads(self.run.call_args.kwargs["input"])
        self.assertEqual((sent["asset_auth"], str(sent["user"])), ("studio", "-2"))
        self.assertFalse({"profile_dir", "seed", "capture_dir"} & sent.keys())
        env = self.run.call_args.kwargs["env"]
        self.assertNotIn("fixture", env.values())
        self.assertEqual(env["KIU_LOCAL_STORES"], "1")
        self.assertNotEqual(env["HOME"], env["TMPDIR"])

    def test_cli_does_not_fall_back_to_live_for_an_empty_file(self):
        with mock.patch.object(mcp, "start_kiu_play") as start, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["play-test", "--file", ""]), 1)
        start.assert_not_called()

    def test_saved_cli_keeps_cloud_access_on_the_host_and_reuses_the_version(self):
        config = {"places": {"sample": {"place_id": 1}}}
        self.run.return_value = authorized()
        with mock.patch.object(mcp, "read_config", return_value=config), \
                mock.patch.object(mcp.Game, "cli", return_value={"latest_version": 7}), \
                mock.patch.object(mcp.Game, "live", side_effect=AssertionError), \
                mock.patch.object(packages, "read_key", return_value="host-only"), \
                mock.patch.object(studio, "download_place", return_value=b"<roblox!sample") as download:
            for _ in range(2):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = cli.main(["--root", str(self.root), "play-test", "--source", "saved",
                                     "--place", "sample", "--asset-auth", "studio"])
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(output.getvalue())["place_source"]["version"], 7)
                self.assertNotIn("host-only", str(self.run.call_args))
        download.assert_called_once()

    def test_old_or_inconsistent_binary_is_rejected_without_retry(self):
        for reply in (complete(), authorized(ok=1), authorized(asset_access={}), authorized(asset_auth="guest"),
                      authorized(player={"from": "studio sign-in", "user_id": 42}),
                      authorized(asset_access={"scope": "saved_static", "authorized": 1, "cache_hits": 1,
                                               "downloaded": 1, "bytes": 80})):
            self.run.reset_mock()
            self.run.return_value = reply
            with self.assertRaisesRegex(RuntimeError, "Update the binary"):
                playtest.play_test(dict(self.request, asset_auth="studio"))
            self.run.assert_called_once()
        self.run.return_value = subprocess.CompletedProcess([], 1, '{"error":"asset_auth: HTTP 403"}', "private")
        with self.assertRaisesRegex(ValueError, "HTTP 403"):
            playtest.play_test(dict(self.request, asset_auth="studio"))

    def test_short_capture_keeps_the_player_and_missing_content_evidence(self):
        run = self.root / "run-00000001"
        run.mkdir()
        request = dict(self.request, capture_dir=str(run), steps=[{"capture": True}], user="Tester",
                       asset_auth="studio")
        self.run.return_value = authorized(stopped="steps done", steps=[{"ok": True, "i": 1}],
                                           visual={"captures": [{"assets_pending": 3}]},
                                           player={"from": "user", "name": "Tester", "user_id": 7})
        result = playtest.play_test(request)
        self.assertEqual(result["player"]["name"], "Tester")
        self.assertEqual(result["asset_access"]["authorized"], 2)
        self.assertIn("pending", result["asset_note"])
        self.assertEqual(result["asset_summary"],
                         "Assets · 5 requested · 2 ready · 3 pending · 0 refused · main reason pending.")
        self.assertEqual(json.loads(Path(result["log"]).read_text("utf-8"))["asset_summary"], result["asset_summary"])
        self.assertEqual(json.loads(Path(result["log"]).read_text("utf-8"))["asset_note"], result["asset_note"])

    def test_old_binary_cannot_open_a_profile_with_studio_access(self):
        profile = self.root / "profile"
        self.run.return_value = subprocess.CompletedProcess([], 1, '{"error":"file is required"}', "")
        with self.assertRaisesRegex(RuntimeError, "before opening a profile"):
            playtest.play_test(dict(self.request, asset_auth="studio", profile_dir=str(profile), reset_profile=True))
        self.run.assert_called_once()
        self.assertEqual(json.loads(self.run.call_args.kwargs["input"]), {"asset_auth": None})
        env = self.run.call_args.kwargs["env"]
        self.assertEqual(env["HOME"], env["TMPDIR"])
        self.assertFalse(profile.exists())

    def test_profile_preflight_and_play_have_independent_io(self):
        calls = []

        def run(command, *, input, job, **kwargs):
            self.assertFalse(job._io_ready.is_set())
            calls.append(json.loads(input))
            if len(calls) == 1:
                job._io_ready.set()
                return subprocess.CompletedProcess([], 1, '{"error":"asset_auth must be studio or omitted"}', "")
            return authorized(player={"from": "profile", "name": "Player2", "user_id": -2})

        self.run.side_effect = run
        profile = str(self.root / "profile")
        job = playtest.Job(dict(self.request, asset_auth="studio", profile_dir=profile))
        self.assertTrue(job.wait(30))
        self.assertIsNone(job.error)
        self.assertEqual(job.result["player"]["user_id"], -2)
        self.assertEqual(calls[1]["profile_dir"], profile)

    def test_wrong_capture_identity_cannot_publish(self):
        run = self.root / "run-00000002"
        run.mkdir()
        request = dict(self.request, capture_dir=str(run), steps=[{"capture": True}], user=-3)
        self.run.return_value = complete(stopped="steps done", visual={}, player={"from": "user", "user_id": -1})
        with self.assertRaisesRegex(RuntimeError, "simulated user"):
            playtest.play_test(request)
        self.assertFalse((run / "report.json").exists())

    def test_five_snapshot_readers_survive_one_cancellation_and_an_edit(self):
        files = self.root / "studio" / "sample" / "Files"
        files.mkdir(parents=True)
        script = files / "sample.luau"
        script.write_bytes(b"before")
        (files / "ignore.txt").touch()
        folder = self.root / ".studio-workflow" / "play"
        folder.mkdir(parents=True)
        saved = folder / "sample-saved-v1.rbxl"
        saved.write_bytes(b"saved")
        request = {"file": str(saved), "local_scripts": str(files), "steps": [{"capture": True}]}
        pending = threading.Barrier(6, timeout=10)
        release = threading.Event()
        paths = []

        def run(command, *, input, env, job, **kwargs):
            wire = json.loads(input)
            scripts = Path(wire["local_scripts"])
            paths.append((scripts, Path(env["TEMP"]), Path(wire["capture_dir"])))
            self.assertNotIn("profile_dir", wire)
            self.assertFalse((scripts / "ignore.txt").exists())
            pending.wait()
            self.assertTrue(release.wait(10))
            job.raise_if_cancelled()
            self.assertEqual((scripts / script.name).read_bytes(), b"before")
            self.assertEqual(Path(wire["file"]).read_bytes(), b"saved")
            self.assertEqual(wire["steps"], [{"capture": True}])
            return complete(local_scripts={}, visual={}, stopped="steps done", steps=[{"i": 1, "ok": True}])

        self.run.side_effect = run
        jobs = []
        try:
            for _ in range(5):
                area = playtest.CaptureArea(self.root / ".studio-workflow" / "captures")
                jobs.append(playtest.Job(dict(request, capture_dir=str(area.new_run())), captures=area))
            pending.wait()
            jobs[2].cancel()
            script.write_bytes(b"after")
            request["steps"].clear()
        finally:
            release.set()
            for job in jobs:
                self.assertTrue(job.wait(10))
        self.assertIsInstance(jobs[2].error, playtest.Cancelled)
        self.assertIsNone(jobs[2].result)
        for job in jobs[:2] + jobs[3:]:
            self.assertIsNone(job.error)
            self.assertTrue(job.result["ok"])
            self.assertTrue(Path(job.result["log"]).exists())
        for group in zip(*paths):
            self.assertEqual(len(set(group)), 5)
        self.assertFalse(any(a.exists() or b.exists() for a, b, _ in paths))
        self.assertEqual(script.read_bytes(), b"after")

    def test_script_snapshot_precedes_download_and_is_removed_on_failure(self):
        folder = self.root / "Files"
        folder.mkdir()
        (folder / "item.luau").write_bytes(b"fixture")
        snapshots = []

        def fail(job):
            snapshots.append(Path(job.script_snapshot))
            self.assertTrue((snapshots[0] / "item.luau").exists())
            raise RuntimeError("download failed")

        job = playtest.Job(dict(self.request, local_scripts=str(folder)), prepare=fail)
        self.assertTrue(job.wait(30))
        self.assertEqual(str(job.error), "download failed")
        self.assertFalse(snapshots[0].exists())
        with mock.patch.object(play_inputs, "MAX_BYTES", 1), self.assertRaisesRegex(ValueError, "snapshot limit"):
            playtest.play_test(dict(self.request, local_scripts=str(folder)))
        self.run.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows path and handle timestamps")
    def test_script_snapshot_compares_change_times_on_the_same_handle(self):
        source = self.root / "Files"
        source.mkdir()
        path = source / "item.luau"
        path.write_bytes(b"fixture")
        stamp = path.lstat()
        handle = mock.Mock(wraps=stamp)
        for key in ("st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns", "st_nlink", "st_birthtime_ns"):
            setattr(handle, key, getattr(stamp, key, None))
        handle.st_ctime_ns = stamp.st_ctime_ns + 100
        for name, last in (("stable", handle), ("changed", stamp)):
            scratch = self.root / name
            scratch.mkdir()
            with mock.patch.object(os, "fstat", side_effect=[handle, last]):
                if name == "changed":
                    with self.assertRaisesRegex(ValueError, "changed during snapshot"):
                        play_inputs.snapshot_scripts(str(source), scratch, None)
                else:
                    play_inputs.snapshot_scripts(str(source), scratch, None)
                    self.assertEqual((scratch / "Files/item.luau").read_bytes(), b"fixture")

    def test_a_changed_saved_copy_cannot_pass(self):
        folder = self.root / "play"
        folder.mkdir()
        path = folder / "sample-saved-v3.rbxl"
        path.write_bytes(b"immutable")

        def mutate(*args, **kwargs):
            path.write_bytes(b"modified during run")
            return complete()

        self.run.side_effect = mutate
        with self.assertRaisesRegex(ValueError, "saved place changed"):
            playtest.play_test({"file": str(path)})

    def test_cache_hit_timestamp_is_not_a_new_version(self):
        with play_inputs.saved_copy(self.place):
            os.utime(self.place, (100, 100))

    @unittest.skipIf(os.name == "nt", "Windows prevents replacement while open")
    def test_concurrent_posix_publication_must_match_the_open_version(self):
        other = self.root / "other"
        with play_inputs.saved_copy(self.place):
            other.write_bytes(b"fixture")
            other.replace(self.place)
        with self.assertRaisesRegex(ValueError, "saved place changed"), play_inputs.saved_copy(self.place):
            other.write_bytes(b"changed")
            other.replace(self.place)

    def test_profile_cannot_redirect_a_reset(self):
        profile = self.root / "profile"
        profile.mkdir()
        try:
            (profile / "data").symlink_to(self.root, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        with self.assertRaisesRegex(ValueError, "profile_dir"):
            playtest.play_test(dict(self.request, profile_dir=str(profile), reset_profile=True))
        self.run.assert_not_called()

    def test_performance_references_distinguish_authorized_content(self):
        game = mock.Mock(root=self.root, state=self.root / ".studio-workflow")
        self.assertNotEqual(performance._scenario(game, self.request, {}),
                            performance._scenario(game, dict(self.request, asset_auth="studio"), {}))


class PlayTreeTest(unittest.TestCase):
    def setUp(self):
        child = self.child = mock.Mock(pid=321, returncode=None, stdin=io.BytesIO(),
                                      stdout=io.BytesIO(), stderr=io.BytesIO())
        child.poll.side_effect = lambda: child.returncode

        def reap(timeout):
            child.returncode = -9
            return child.returncode

        child.wait.side_effect = reap
        self.spawn = self.enterContext(mock.patch.object(subprocess, "Popen", return_value=child))
        self.system = self.enterContext(mock.patch.object(play_process, "os"))
        self.attach = self.enterContext(mock.patch.object(play_process, "_windows_job"))
        self.guard = self.enterContext(mock.patch.object(play_process, "_guard"))

    def invoke(self):
        return play_process.run(["play_test"], input="{}", timeout=0, env={"TMPDIR": "private"}, creationflags=0)

    def test_timeout_terminates_only_the_new_posix_group_before_reaping(self):
        self.system.name = "posix"
        with mock.patch.object(signal, "SIGKILL", 9, create=True), self.assertRaises(subprocess.TimeoutExpired):
            self.invoke()
        self.assertTrue(self.spawn.call_args.kwargs["start_new_session"])
        self.assertEqual(self.spawn.call_args.kwargs["cwd"], "private")
        self.system.killpg.assert_called_once_with(321, 9)
        self.assertEqual(self.guard.method_calls, [mock.call.add(321), mock.call.remove(321)])
        self.child.wait.assert_called_once()
        self.child.kill.assert_not_called()
        self.attach.assert_not_called()
        play_process._kill_group(self.child)
        self.assertEqual(self.system.killpg.call_count, 1)

    def test_windows_timeout_closes_only_the_private_job_handle(self):
        self.system.name = "nt"
        with self.assertRaises(subprocess.TimeoutExpired):
            self.invoke()
        self.attach.assert_called_once_with(self.child)
        self.attach.return_value.assert_called_once_with()
        self.system.killpg.assert_not_called()
        self.child.kill.assert_not_called()
        self.child.wait.assert_called_once()

    def test_failed_assignment_sends_no_input_and_reaps_the_child(self):
        self.system.name = "nt"
        self.attach.side_effect = PermissionError
        self.child.stdin = mock.Mock()
        with self.assertRaisesRegex(RuntimeError, "No request"):
            self.invoke()
        self.child.stdin.write.assert_not_called()
        self.child.kill.assert_called_once()
        self.child.wait.assert_called_once()
