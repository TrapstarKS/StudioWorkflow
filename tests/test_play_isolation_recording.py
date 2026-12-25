"""Synthetic reports, local disposable files and mocked processes only."""

import contextlib
from fractions import Fraction
import io
import json
import math
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import bridge, mcp, packages, performance, play_process, play_video, playtest, studio


def reply(obj, code=0):
    return subprocess.CompletedProcess([], code, json.dumps(obj), "")


def coverage():
    return {"scope": "saved_static", "total": 100, "authorized": 99, "downloaded": 70, "cache_hits": 29,
            "failed": 1, "bytes": 83886080, "complete": False, "truncated": False,
            "reasons": {"http_403": {"count": 1, "samples": [{"id": 5, "kind": "texture", "stage": "permission"}],
                                      "truncated": False}}}


PROBE = reply({"error": "seed_assets requires only file and asset_auth studio"}, 1)
find_media = play_video._find


def metadata(count, rate, size=(8, 4)):
    fps = Fraction(rate).limit_denominator(1_000_000)
    tick = fps.denominator * 50
    stream = {"codec_name": "h264", "codec_type": "video", "nb_frames": str(count),
              "width": size[0], "height": size[1], "time_base": f"1/{fps.numerator * 50}",
              "duration_ts": count * tick}
    return {"streams": [stream], "packets": [
        {"dts": i * tick, "pts": i * tick, "duration": tick, "size": "8", "flags": "K__" if i == 0 else "___"}
        for i in range(count)]}


def framecrc(info):
    stream = info["streams"][0]
    return "\n".join([
        f'#tb 0: {stream["time_base"]}', "#media_type 0: video", "#codec_id 0: h264",
        f'#dimensions 0: {stream["width"]}x{stream["height"]}', "#sar 0: 1/1",
        *(f'0, {p["dts"]:10}, {p["pts"]:10}, {p["duration"]:8}, {p["size"]}, 0x00000001, F=0x0'
          for p in info["packets"])])


class Recording(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.file = self.root / "place.rbxl"
        self.file.write_bytes(b"fixture")
        self.request = {"file": str(self.file)}
        self.binary = self.root / "play_test"
        self.enterContext(mock.patch.object(playtest, "play_binary", return_value=self.binary))
        self.enterContext(mock.patch.object(playtest, "workspace_binary", return_value=self.binary))
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        self.run = self.enterContext(mock.patch.object(play_process, "run"))
        self.encoder = self.enterContext(mock.patch.object(play_video, "encoder", return_value=Path("ffmpeg")))
        self.probe = self.enterContext(mock.patch.object(play_video, "_find", return_value=None))

    def test_seed_refuses_legacy_before_disclosing_file(self):
        self.run.return_value = reply({"error": "file is required"}, 1)
        with self.assertRaisesRegex(RuntimeError, "No file was sent"):
            playtest.seed_assets(dict(self.request, asset_account="studio"))
        self.run.assert_called_once()
        self.assertNotIn("file", json.loads(self.run.call_args.kwargs["input"]))
        env = self.run.call_args.kwargs["env"]
        self.assertEqual(env["HOME"], env["TMPDIR"])

    def test_seed_is_explicit_and_never_accepts_game_input(self):
        for field in ({}, {"asset_auth": None}, {"asset_account": False}, {"asset_auth": "studio", "user": 8},
                      {"asset_auth": "studio", "steps": []}, {"asset_account": "studio", "asset_auth": "other"},
                      {"asset_auth": "studio", "profile_dir": "save"}, {"asset_auth": "studio", "asset_ids": [1]}):
            with self.subTest(field=field), self.assertRaises(ValueError):
                playtest.seed_assets(dict(self.request, **field))
        self.run.assert_not_called()

    def test_seed_complete_requires_confirmation_without_player(self):
        complete = dict(coverage(), total=99, failed=0, complete=True, reasons={})
        seed = {"ok": True, "seed_assets": True, "asset_auth": "studio", "asset_access": complete}
        request = dict(self.request, asset_auth="studio")
        self.run.side_effect = [PROBE, reply(seed)]
        self.assertEqual(playtest.seed_assets(request), seed)
        for invalid in (dict(seed, player={"from": "default"}), dict(seed, seed_assets=False), dict(seed, ok=False)):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(RuntimeError, "without Play"):
                self.run.side_effect = [PROBE, reply(invalid)]
                playtest.seed_assets(request)

    def test_cli_seed_alias_surfaces_partial_and_never_plays(self):
        for command, flag in (("seed_assets", "--asset-account"), ("seed-assets", "--asset-auth")):
            self.run.side_effect = [PROBE, reply({"ok": False, "seed_assets": True, "asset_auth": "studio",
                                                  "asset_access": coverage()})]
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(mcp.Game, "live", side_effect=AssertionError):
                status = cli.main([command, "--root", str(self.root), "--file", self.file.name, flag, "studio"])
            result = json.loads(out.getvalue())
            self.assertEqual(status, 1)
            self.assertEqual(result["asset_access"], coverage())
            self.assertIn("403", result["asset_note"])
            self.assertEqual(self.run.call_args.args[0], [str(self.binary), "--seed-assets", "--asset-auth", "studio"])
            self.assertEqual(json.loads(self.run.call_args.kwargs["input"]), dict(self.request, asset_auth="studio"))
        self.encoder.assert_not_called()

    def test_partial_coverage_and_alias_keep_guest_and_sample(self):
        self.run.return_value = reply({"ok": True, "asset_auth": "studio", "asset_access": coverage(),
                                       "player": {"from": "default", "user_id": -1}, "assets_failed": 3})
        report = playtest.play_test(dict(self.request, asset_account="studio", asset_auth="studio"))
        self.assertTrue(report["ok"])
        self.assertIn("403", report["asset_note"])
        self.assertEqual(report["asset_access"], coverage())
        self.assertIn("incomplete", performance._failure(report))
        self.assertNotIn("asset_account", json.loads(self.run.call_args.kwargs["input"]))

    def test_saved_seed_reuses_the_exact_capture_path_without_a_render(self):
        folder = self.root / ".studio-workflow" / "captures" / "saved"
        folder.mkdir(parents=True)
        saved = folder / "demo-saved-v7.rbxl"
        saved.write_bytes(b"fixture")
        complete = dict(coverage(), total=99, failed=0, complete=True, reasons={})
        self.run.side_effect = [PROBE, reply({"ok": True, "seed_assets": True, "asset_auth": "studio",
                                              "asset_access": complete})]
        config = {"places": {"demo": {"place_id": 1}}}
        with (mock.patch.object(mcp, "read_config", return_value=config),
              mock.patch.object(mcp.Game, "cli", return_value={"latest_version": 7}),
              mock.patch.object(mcp.Game, "live", side_effect=AssertionError),
              mock.patch.object(packages, "read_key", return_value="host-only"),
              mock.patch.object(studio, "download_place", side_effect=AssertionError),
              contextlib.redirect_stdout(io.StringIO())):
            status = cli.main(["seed-assets", "--root", str(self.root), "--source", "saved", "--place", "demo",
                               "--asset-account", "studio"])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(self.run.call_args.kwargs["input"])["file"], str(saved))
        self.assertNotIn("host-only", str(self.run.call_args))
        self.assertFalse(list(folder.parent.glob("run-*")))
        self.encoder.assert_not_called()

    def test_revocation_and_malformed_access_never_become_partial_success(self):
        for invalid in (dict(coverage(), failed=2), dict(coverage(), complete=True), dict(coverage(), truncated=True),
                        dict(coverage(), reasons={"revoked": coverage()["reasons"]["http_403"]}),
                        dict(coverage(), authorized=99.0), dict(coverage(), bytes=2**29)):
            with self.assertRaises(RuntimeError):
                playtest._asset_access({"ok": True, "asset_auth": "studio", "asset_access": invalid})
        self.run.return_value = reply({"error": "asset_auth: HTTP 401, Studio session no longer verified"}, 1)
        with self.assertRaisesRegex(ValueError, "HTTP 401"):
            playtest.play_test(dict(self.request, asset_account="studio"))
        self.run.assert_called_once()

    def test_selected_overlay_reads_only_requested_files(self):
        root = self.root / "studio" / "demo" / "Files"
        scripts = root / "ServerScriptService"
        scripts.mkdir(parents=True)
        for name in ("Changed", "Created", "Unrelated"):
            (scripts / f"{name}.server.luau").write_bytes(name.encode())
        paths = ["studio/demo/Files/ServerScriptService/Changed.server.luau",
                 r"ServerScriptService\Created.server.luau"]

        def binary(*args, input, **kwargs):
            wire = json.loads(input)
            self.assertNotIn("local_script_paths", wire)
            snapshot = Path(wire["local_scripts"])
            self.assertNotEqual(root, snapshot)
            self.assertEqual(sorted(p.read_bytes() for p in snapshot.rglob("*.luau")), [b"Changed", b"Created"])
            return reply({"ok": True, "local_scripts": {"created": [paths[1]]}})

        self.run.side_effect = binary
        job = playtest.Job(dict(self.request, local_scripts=str(root), local_script_paths=paths))
        self.assertTrue(job.wait(30))
        self.assertIsNone(job.error)
        self.assertEqual(job.result["local_scripts"]["created"], [paths[1]])
        config = {"places": {"demo": {"place_id": 1}}}
        with mock.patch.object(mcp, "read_config", return_value=config), contextlib.redirect_stdout(io.StringIO()):
            status = cli.main(["play-test", "--root", str(self.root), "--file", self.file.name, "--place", "demo",
                               "--script", paths[0], "--script", paths[1]])
        self.assertEqual(status, 0)
        self.assertEqual(self.run.call_count, 2)

    def test_script_selection_rejects_escapes_missing_and_collisions(self):
        root = self.root / "studio" / "demo" / "Files"
        root.mkdir(parents=True)
        for paths in ([], ["../a.luau"], ["/a.luau"], ["C:/a.luau"], ["s/a:stream.luau"],
                      ["studio/other/Files/s/a.luau"], ["s/a.luau", "Files/s/A.luau"], ["s/missing.luau"],
                      ["s/name.txt"], ["s/./a.luau"], ["s/a.luau"] * 257):
            with self.subTest(paths=paths[:2]), self.assertRaises(ValueError):
                playtest.play_test(dict(self.request, local_scripts=str(root), local_script_paths=paths))
        self.run.assert_not_called()

    def test_selected_script_cannot_follow_linked_parent(self):
        files = self.root / "Files"
        files.mkdir()
        try:
            (files / "service").symlink_to(self.root, target_is_directory=True)
        except OSError as error:
            self.skipTest(str(error))
        with self.assertRaisesRegex(ValueError, "local_scripts"):
            playtest.play_test(dict(self.request, local_scripts=str(files), local_script_paths=["service/a.luau"]))
        self.run.assert_not_called()

    def test_only_the_read_only_status_retries_a_lock(self):
        with mock.patch.object(cli, "Workspace") as workspace, mock.patch.object(cli.time, "sleep"), \
                mock.patch.object(studio, "save_status") as status:
            workspace.return_value.config = {"places": {"demo": {}}}
            status.side_effect = [sqlite3.OperationalError("database is locked"), {"latest_version": 9}]
            self.assertEqual(cli.saved_status(self.root, "demo")["latest_version"], 9)
            self.assertEqual(workspace.return_value.close.call_count, 2)
            workspace.assert_called_with(self.root, read_only=True)
            status.side_effect = sqlite3.OperationalError("disk I/O error")
            with self.assertRaisesRegex(sqlite3.OperationalError, "disk I/O"):
                cli.saved_status(self.root, "demo")
            self.assertEqual(status.call_count, 3)
            status.side_effect = sqlite3.OperationalError("database is locked")
            with self.assertRaisesRegex(RuntimeError, "No Play"):
                cli.saved_status(self.root, "demo")
            self.assertEqual(status.call_count, 6)
        self.run.assert_not_called()

    def test_index_initialization_is_never_retried(self):
        with mock.patch.object(cli, "Workspace") as workspace:
            workspace.side_effect = [bridge.WorkspaceUnavailable("missing"), sqlite3.OperationalError("database is locked")]
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                cli.saved_status(self.root, "demo")
            self.assertEqual(workspace.call_args_list, [mock.call(self.root, read_only=True), mock.call(self.root)])
        self.run.assert_not_called()

    def test_live_and_source_errors_are_actionable(self):
        with self.assertRaisesRegex(ValueError, "saved"):
            playtest.capture_plan({"steps": [{"capture": True}], "source": "last"})
        self.assertTrue(playtest.capture_plan({"steps": [{"capture": True}], "source": "live"}))
        self.run.return_value = reply({"ok": False, "probe": {"error": {"message": "lacking capability PluginOrOpenCloud"}}})
        report = playtest.play_test(self.request)
        self.assertIn("Script.Source", report["probe_note"])
        self.assertFalse(report["ok"])
        self.run.assert_called_once()

    def test_bad_video_option_precedes_a_download(self):
        invalid = [{"video": True, "fps": fps} for fps in (True, None, "8", 0, -1, 61, float("inf"), float("nan"))]
        invalid += [{"video": 1}, {"fps": 2}, {"video": True, "path": "movie.mp4"}, {"video": {"url": "fixture"}}]
        for shot in invalid:
            with self.subTest(shot=shot), self.assertRaises(ValueError):
                playtest.capture_plan(dict(self.request, steps=[{"capture": shot}]))
        for values in ({"times": 1801}, {"times": 901}, {"times": 2.5}, {"every": True}, {"every": 0},
                       {"every": float("nan")}, {"optional": True}):
            with self.assertRaises(ValueError):
                playtest.capture_plan(dict(self.request, steps=[{"capture": {"video": True}, **values}]))
        with self.assertRaises(ValueError):
            playtest.capture_plan(dict(self.request, steps=[{"capture": {"video": True, "fps": f}} for f in (10, 30)]))
        self.run.assert_not_called()
        self.encoder.assert_not_called()

    def capture(self, steps, **options):
        area = playtest.CaptureArea(self.root / ".studio-workflow" / "captures")
        folder = area.new_run()
        shots = []
        entries = []
        count = tick = png_bytes = 0
        for i, step in enumerate(steps, 1):
            shot = step["capture"]
            filming = isinstance(shot, dict) and shot.get("video")
            times = step.get("times", 1)
            if filming:
                start = count
                fps = shot.get("fps", 1 / step.get("every", 1 / 30))
                if "duration" in shot:
                    times = round(shot["duration"] * fps)
            for _ in range(times):
                n = len(shots) + 1
                path = folder / f"frame-{n:03}.png"
                path.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", 8, 4)
                                 + b"\x08\x06\0\0\0" + bytes([n % 256]) * 32)
                shots.append({"frame": n, "run": folder.name, "path": str(path), "width": 8, "height": 4})
                png_bytes += path.stat().st_size
                if filming:
                    tick = math.floor(count * 60 / fps + .5)
                    count += 1
                    shots[-1].update(video_step=i, video_index=count, simulation_tick=tick, game_time=tick / 60,
                                     ms={"total": 40})
            entries.append({"i": i, "times": times, "ok": True, "frames": len(shots), "capture": True})
            if filming:
                entries[-1]["video"] = {"fps": fps, "requested": times, "completed_intervals": times,
                                         "start_tick": math.floor(start * 60 / fps + .5),
                                         "expected_end_tick": math.floor(count * 60 / fps + .5)}
        self.shots = shots
        self.report = {"ok": True, "visual": {"frames": len(shots), "captures": shots}, "steps": entries,
                       "stopped": "steps done"}
        if count:
            self.report["visual"].update(mode="play", video_requested=count, video_frames=count, simulation_hz=60,
                                         video_intervals=count, sampling_complete=True, video_fps=fps, png_bytes=png_bytes)
        self.run.side_effect = self.process
        self.folder = folder
        return dict(self.request, capture_dir=str(folder), steps=steps, **options)

    def process(self, command, *, input, env, **kwargs):
        if isinstance(input, str):
            self.sent = json.loads(input)
            if "video_frames" in self.report["visual"]:
                self.assertTrue(any(isinstance(action.get("capture"), dict) and action["capture"].get("video")
                                    for action in self.sent["steps"]))
                self.assertEqual(self.sent["mode"], "play")
            return reply(self.report)
        self.assertNotIn(str(self.folder), str(command))
        self.assertNotIn("PATH", env)
        self.assertEqual(kwargs["stdout_limit"], play_video.MAX_METADATA)
        self.assertIs(kwargs["fail_on_stderr"], True)
        self.assertNotIn("-r", command)
        if input == b"":
            self.assertEqual(Path(env["TMPDIR"]), self.scratch)
            self.assertEqual(command[command.index("-i") + 1], "video.mp4")
            self.assertEqual(command[command.index("-protocol_whitelist") + 1], "file")
            self.assertEqual(kwargs["timeout"], 30)
            info = metadata(len(self.frame_numbers), self.rate)
            if command[0] == "ffprobe":
                return reply(info)
            self.assertIn("framecrc", command)
            self.assertEqual(command[command.index("-c:v") + 1], "copy")
            return subprocess.CompletedProcess(command, 0, framecrc(info), "")
        self.assertEqual(command[0], "ffmpeg")
        self.assertIn("pipe:0", command)
        self.assertNotIn("-vf", command)
        self.assertEqual(command[command.index("-fps_mode") + 1], "passthrough")
        self.rate = Fraction(command[command.index("-framerate") + 1])
        self.scratch = Path(env["TMPDIR"])
        blocks = list(input)
        self.frame_numbers = [block[-1] for block in blocks[1::2]]
        (self.scratch / "video.mp4").write_bytes(b"\0\0\0\x20ftyp" + bytes(32 + len(self.frame_numbers) * 8))
        return subprocess.CompletedProcess(command, 0, f"frame={len(self.frame_numbers)}\nprogress=end\n", "")

    def test_50_plus_40_steps_keep_duration_and_full_report(self):
        request = self.capture([{"capture": {"video": True}, "times": n, "every": .12} for n in (50, 40)])
        self.shots[55]["missing"] = {"textures": [123, "untrusted"], "saved_assets": True}
        job = playtest.Job(request)
        self.assertTrue(job.wait(10))
        self.assertIsNone(job.error)
        result = job.result
        self.assertEqual(self.frame_numbers, list(range(1, 91)))
        self.assertEqual(result["video"]["duration_seconds"], 10.8)
        self.assertEqual(result["video"]["frames"], 90)
        self.assertEqual(self.rate, Fraction(25, 3))
        self.assertEqual(result["video"]["verification"]["source"], "ffmpeg_framecrc")
        self.assertEqual(result["video"]["simulation_seconds"], 10.8)
        self.assertTrue(Path(result["video"]["path"]).is_file())
        self.assertFalse(self.scratch.exists())
        self.assertEqual(result["visual"]["captures_omitted"], 88)
        self.assertEqual(result["visual"]["missing"]["textures"]["samples"], [123])
        self.assertEqual(result["visual"]["missing"]["saved_assets"]["frames"], 1)
        log = json.loads(Path(result["log"]).read_text("utf-8"))
        self.assertEqual(log["visual"]["captures"], self.shots)
        self.assertEqual(log["video"], result["video"])
        self.assertIn("video", request["steps"][0]["capture"])

    def test_duration_sets_simulation_frame_count_and_real_time_budget(self):
        self.probe.return_value = Path("ffprobe")
        action = {"capture": {"video": True, "fps": 60, "duration": 1}}
        result = playtest.play_test(self.capture([action]))
        self.assertTrue(result["ok"])
        self.assertEqual(self.sent["steps"], [action])
        self.assertEqual(self.sent["real_seconds"], 600)
        self.assertEqual(self.run.call_args_list[0].kwargs["timeout"], 610)
        self.assertEqual(self.frame_numbers, list(range(1, 61)))
        self.assertEqual((result["video"]["duration_seconds"], result["video"]["fps"]), (1, 60))
        self.assertEqual(result["video"]["verification"]["source"], "ffprobe")
        self.assertEqual(result["video"]["requested_fps"], 60)
        self.assertEqual(result["video"]["simulation_fps"], 60)
        self.assertEqual(result["video"]["render_fps"], 25)
        self.assertEqual(result["video"]["render_wall_seconds"], 2.4)
        self.assertEqual(result["video"]["captured_frames"], 60)
        self.assertEqual(result["video"]["requested_frames"], 60)
        self.assertEqual(result["visual"]["captures"][-1]["simulation_tick"], 59)
        long = {"capture": {"video": True, "fps": 60, "duration": 21.6}}
        self.assertEqual(playtest.step_repetitions([long]), (1296,))
        self.assertEqual(playtest.capture_plan(dict(self.request, steps=[long]))[1][0], 1296)
        game = mock.Mock(root=self.root, state=self.root / ".studio-workflow")
        scenario = dict(self.request, steps=[long])
        self.assertEqual(performance._scenario(game, scenario, {}),
                         performance._scenario(game, dict(scenario, real_seconds=600), {}))
        self.assertNotEqual(performance._scenario(game, scenario, {}),
                            performance._scenario(game, dict(scenario, real_seconds=45), {}))

    def test_cli_keeps_verified_timing_separate_from_incomplete_assets(self):
        steps = [{"capture": {"video": True, "fps": 60}, "times": 2}]
        self.capture(steps)
        self.report.update(player={"from": "user", "user_id": 42}, asset_auth="studio", asset_access=coverage())
        output = io.StringIO()
        with (mock.patch.object(playtest.CaptureArea, "new_run", return_value=self.folder),
              mock.patch.object(mcp.Game, "live", side_effect=AssertionError), contextlib.redirect_stdout(output)):
            status = cli.main(["--root", str(self.root), "play-test", "--file", self.file.name, "--steps",
                               json.dumps(steps), "--asset-account", "studio", "--user", "42"])
        report = json.loads(output.getvalue())
        self.assertEqual(status, 1)
        self.assertTrue(report["render_incomplete"])
        self.assertEqual(report["asset_access"]["reasons"]["http_403"]["samples"][0]["id"], 5)
        self.assertIn("403", report["asset_note"])
        self.assertEqual(report["player"]["user_id"], 42)
        self.assertEqual(self.sent["steps"], steps)
        self.assertEqual(self.sent["asset_auth"], "studio")
        self.assertNotIn("asset_account", self.sent)
        self.assertTrue(report["video"]["ok"])
        self.assertEqual(report["video"]["verification"]["fps"], 60)
        self.assertEqual(Path(report["video"]["path"]), self.folder / "video.mp4")
        self.assertTrue(Path(report["log"]).is_file())

    def test_changed_clock_or_legacy_binary_never_reaches_encoder(self):
        for key, value in (("simulation_tick", 3), ("game_time", 0), ("video_step", 2), ("video_index", 1),
                           ("simulation_hz", None), ("video_frames", False), ("png_bytes", 20),
                           ("video_intervals", 1), ("sampling_complete", False)):
            with self.subTest(field=key):
                self.run.reset_mock()
                request = self.capture([{"capture": {"video": True}, "times": 2}])
                target = self.shots[-1] if key in self.shots[-1] else self.report["visual"]
                target[key] = value
                result = playtest.play_test(request)
                self.assertFalse(result["ok"])
                self.assertFalse(result["video"]["ok"])
                self.assertTrue(Path(result["log"]).is_file())
                self.run.assert_called_once()

    def test_full_hd720_sequence_has_distinct_60hz_and_mp4_timestamps(self):
        count = 1296
        start = 215
        steps = [{"capture": {"video": True, "fps": 60, "duration": 21.6}}]
        plan = play_video.plan(steps, playtest.capture_plan(dict(self.request, steps=steps, device="1280x720")))
        shots = [{"video_step": 1, "video_index": i + 1, "simulation_tick": i + start,
                  "game_time": (i + start) / 60, "ms": {"total": 80}} for i in range(count)]
        visual = dict(mode="play", captures=shots, frames=count, video_fps=60, simulation_hz=60, video_frames=count,
                      video_intervals=count, video_requested=count, sampling_complete=True, png_bytes=1000 * count)
        timings = play_video._timing(visual, plan)
        detail = {"fps": 60, "requested": count, "start_tick": start, "expected_end_tick": start + count,
                  "completed_intervals": count}
        play_video._intervals([{"i": 1, "ok": True, "times": count, "video": detail}], visual, plan, timings)
        self.assertEqual((timings["simulation_seconds"], timings["simulation_fps"], timings["render_fps"]),
                         (21.6, 60, 12.5))
        self.assertEqual(shots[-1]["simulation_tick"], timings["end_tick"] - 1)
        info = metadata(count, 60, (1280, 720))
        for probe, text in ((True, json.dumps(info)), (False, framecrc(info))):
            with self.subTest(probe=probe):
                actual = play_video._inspect_packets(text, probe, plan, (1280, 720), 20000)
                self.assertEqual((actual["frames"], actual["fps"], actual["duration_seconds"]), (1296, 60, 21.6))
        shots[751] = dict(shots[751], simulation_tick=start + 750, game_time=(start + 750) / 60)
        with self.assertRaises(play_video.ScheduleError):
            play_video._timing(visual, plan)
        self.run.assert_not_called()

    def test_bad_step_metadata_and_lost_final_interval_keep_png_only(self):
        for change in ({"fps": 60}, {"completed_intervals": 1}, {"expected_end_tick": 3}, {"start_tick": 1},
                       {"requested": True}):
            with self.subTest(change=change):
                self.run.reset_mock()
                request = self.capture([{"capture": {"video": True}, "times": 2}])
                self.report["steps"][0]["video"].update(change)
                result = playtest.play_test(request)
                self.assertFalse(result["ok"])
                self.assertIn("intervals", result["video"]["error"])
                self.assertEqual(result["video"]["captured_frames"], 2)
                self.assertEqual(len(list(self.folder.glob("*.png"))), 2)
                self.run.assert_called_once()

    def test_every_packet_and_file_size_are_required_even_if_stream_rate_is_correct(self):
        steps = [{"capture": {"video": True, "fps": 60}, "times": 3}]
        plan = play_video.plan(steps, playtest.capture_plan(dict(self.request, steps=steps)))
        for key, value in (("dts", 0), ("pts", 51), ("duration", 51), ("size", 0), ("size", "5000")):
            info = metadata(3, 60)
            info["packets"][1][key] = value
            for probe, text in ((True, json.dumps(info)), (False, framecrc(info))):
                with self.subTest(probe=probe, key=key, value=value), self.assertRaises(ValueError):
                    play_video._inspect_packets(text, probe, plan, (8, 4), 1000)
        for change in ({"duration_ts": 149}, {"nb_frames": "2"}, {"width": 9}, {"time_base": "1/0"}):
            info = metadata(3, 60)
            info["streams"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                play_video._inspect_packets(json.dumps(info), True, plan, (8, 4), 1000)
        info = metadata(3, 60)
        info["packets"][-1]["flags"] = "_C"
        with self.assertRaises(ValueError):
            play_video._inspect_packets(json.dumps(info), True, plan, (8, 4), 1000)
        info["packets"].pop()
        with self.assertRaises(ValueError):
            play_video._inspect_packets(framecrc(info), False, plan, (8, 4), 1000)

    def test_failed_verification_never_retries_or_publishes_an_unverified_video(self):
        for probe in (None, Path("ffprobe")):
            with self.subTest(probe=probe):
                request = self.capture([{"capture": {"video": True}, "times": 3}])
                self.probe.return_value = probe
                self.run.reset_mock()

                def invalid(*args, **kwargs):
                    result = self.process(*args, **kwargs)
                    if kwargs["input"] == b"":
                        result.stdout = "bad metadata"
                    return result

                self.run.side_effect = invalid
                report = playtest.play_test(request)
                self.assertFalse(report["ok"])
                self.assertIn("ffprobe" if probe else "framecrc", report["video"]["error"])
                self.assertNotIn("fps", report["video"])
                self.assertEqual(report["video"]["simulation_fps"], 30)
                self.assertEqual(self.run.call_count, 3)
                self.assertFalse((self.folder / "video.mp4").exists())
                self.assertFalse(self.scratch.exists())
                self.assertTrue(Path(report["log"]).exists())
                self.assertTrue(Path(self.shots[0]["path"]).exists())

    def test_no_visual_report_preserves_failed_video_log(self):
        request = self.capture([{"capture": {"video": True}}])
        self.run.side_effect = [reply({"ok": False, "stopped": "time cap", "steps": []})]
        report = playtest.play_test(request)
        self.assertFalse(report["video"]["ok"])
        self.assertIsNone(report["video"]["captured_frames"])
        self.assertNotIn("fps", report["video"])
        self.assertTrue(Path(report["log"]).is_file())
        self.run.assert_called_once()

    def test_media_error_channel_is_strict_and_does_not_echo_output(self):
        with mock.patch.object(play_process, "_pipe_ready", return_value=lambda: True):
            error = play_process._transfer(io.BytesIO(b"bad packet detail"), "stderr", None, bytearray(),
                                           threading.Event(), None, fail_on_stderr=True)
            self.assertEqual(error, "Media process reported an error.")
            error = play_process._transfer(io.BytesIO(b"12345"), "stdout", None, bytearray(),
                                           threading.Event(), None, stdout_limit=4)
            self.assertIn("exceeded 4 bytes", error)

    def test_changed_verified_file_is_never_published(self):
        area = playtest.CaptureArea(self.root / ".studio-workflow" / "captures")
        target = area.new_run() / "video.mp4"
        source = self.root / "out.mp4"
        source.write_bytes(bytes(100))
        info = source.stat()
        for changed in (bytes(30), bytes(300)):
            source.write_bytes(changed)
            with source.open("rb") as stream, self.assertRaisesRegex(ValueError, "changed"):
                area.publish(target, stream, None, expected=info)
            self.assertFalse(target.exists())
            self.assertFalse(any(area.run.glob("*.tmp")))

    def test_verification_can_time_out_without_losing_sources(self):
        request = self.capture([{"capture": {"video": True}}])

        def timeout(*args, **kwargs):
            if kwargs["input"] == b"":
                raise subprocess.TimeoutExpired("ffmpeg", 30)
            return self.process(*args, **kwargs)

        self.run.side_effect = timeout
        result = playtest.play_test(request)
        self.assertIn("verification exceeded 30 seconds", result["video"]["error"])
        self.assertFalse(self.scratch.exists())
        self.assertFalse((self.folder / "video.mp4").exists())
        self.assertTrue(Path(self.shots[0]["path"]).exists())
        self.assertEqual(self.run.call_count, 3)

    def test_cancel_during_packet_inspection_does_not_publish(self):
        request = self.capture([{"capture": {"video": True}}])

        def cancel(*args, **kwargs):
            result = self.process(*args, **kwargs)
            if kwargs["input"] == b"":
                kwargs["job"].cancel()
            return result

        self.run.side_effect = cancel
        job = playtest.Job(request)
        self.assertTrue(job.wait(30))
        self.assertIsInstance(job.error, playtest.Cancelled)
        self.assertFalse(self.scratch.exists())
        self.assertFalse((self.folder / "video.mp4").exists())
        self.assertTrue(Path(self.shots[0]["path"]).exists())

    def test_capture_modes_and_timing_conflicts_fail_before_play(self):
        action = {"capture": {"video": True, "fps": 60}}
        invalid = [
            {"steps": [dict(action, every=.12)]}, {"mode": "edit", "steps": [action]},
            {"steps": [action, {"capture": {"video": True, "fps": 20}}]},
            {"steps": [action, {"capture": True}, action]}, {"steps": [action, {"wait": 1}, action]},
            {"steps": [action, {"capture": True, "times": 101}]},
            {"steps": [{"capture": dict(action["capture"], duration=1), "times": 60}]},
            {"steps": [dict(action, times=1800), {"capture": True}]},
        ]
        invalid.extend({"steps": [{"capture": dict(action["capture"], duration=value)}]}
                       for value in (True, 0, .125, 31, float("nan"), float("inf"), "1"))
        for options in invalid:
            with self.subTest(options=options), self.assertRaises(ValueError):
                playtest.capture_plan(dict(self.request, **options))
        self.run.assert_not_called()

    def test_png_only_steps_stay_out_of_video(self):
        request = self.capture([{"capture": True}, {"capture": {"video": True, "fps": 4}, "times": 4}])
        result = playtest.play_test(request)
        self.assertEqual(self.frame_numbers, [2, 3, 4, 5])
        self.assertEqual(result["video"]["duration_seconds"], 1)
        self.assertEqual(len(list(self.folder.glob("*.png"))), 5)

    def test_png_mode_never_searches_for_ffmpeg(self):
        request = self.capture([{"capture": {"video": False}}])
        result = playtest.play_test(request)
        self.assertNotIn("video", result)
        self.encoder.assert_not_called()

    def test_encoder_absence_preserves_images_and_log(self):
        self.encoder.return_value = None
        result = playtest.play_test(self.capture([{"capture": {"video": True}}]))
        self.assertFalse(result["ok"])
        self.assertIn("FFmpeg", result["video"]["error"])
        self.assertTrue(Path(result["log"]).exists())
        self.assertTrue(Path(self.shots[0]["path"]).exists())
        self.assertFalse((self.folder / "video.mp4").exists())

    def test_encoder_ignores_relative_and_workspace_executables(self):
        name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
        candidate = self.root / name
        candidate.write_bytes(b"fixture")
        candidate.chmod(0o700)
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join(("", ".", "tools", str(self.root)))}):
            os.environ.pop("STUDIOWORKFLOW_FFMPEG", None)  # a machine may name its own, which ends the search
            self.assertIsNone(find_media(self.root, "ffmpeg"))
            self.assertIsNone(find_media(self.root, "ffprobe", candidate))
        self.run.assert_not_called()

    def test_out_of_order_or_external_frame_never_reaches_encoder(self):
        for bad in ({"frame": 2}, {"path": "https://invalid.example/picture.png"}, {"width": 123}, {"run": "other"}):
            self.run.reset_mock()
            request = self.capture([{"capture": {"video": True}, "times": 2}])
            self.shots[0].update(bad)
            result = playtest.play_test(request)
            self.assertFalse(result["video"]["ok"])
            self.run.assert_called_once()

    def test_video_never_replaces_existing_target(self):
        request = self.capture([{"capture": {"video": True}}])
        target = self.folder / "video.mp4"
        target.write_bytes(b"keep")
        result = playtest.play_test(request)
        self.assertFalse(result["ok"])
        self.assertEqual(target.read_bytes(), b"keep")
        self.assertFalse(any(self.folder.glob("*.tmp")))

    def test_encoder_cannot_replace_missing_samples_by_duplication(self):
        def duplicated(*args, **kwargs):
            result = self.process(*args, **kwargs)
            if not isinstance(kwargs["input"], str):
                result.stdout += "dup_frames=1\ndrop_frames=1\n"
            return result

        request = self.capture([{"capture": {"video": True}, "times": 2}])
        self.run.side_effect = duplicated
        result = playtest.play_test(request)
        self.assertFalse(result["video"]["ok"])
        self.assertFalse((self.folder / "video.mp4").exists())
        self.assertFalse(self.scratch.exists())
        self.assertEqual(len(list(self.folder.glob("*.png"))), 2)

    def test_timeout_keeps_png_and_does_not_retry_play(self):
        request = self.capture([{"capture": {"video": True}}])
        self.run.side_effect = [reply(self.report), subprocess.TimeoutExpired("ffmpeg", 90)]
        result = playtest.play_test(request)
        self.assertIn("90 seconds", result["video"]["error"])
        self.assertTrue(Path(self.shots[0]["path"]).exists())
        self.assertFalse((self.folder / "video.mp4").exists())
        self.assertEqual(self.run.call_count, 2)

    def test_cancellation_during_video_discards_output(self):
        request = self.capture([{"capture": {"video": True}}])

        def cancel(command, *, job, input, **kwargs):
            if isinstance(input, str):
                return reply(self.report)
            job.cancel()
            raise playtest.Cancelled()

        self.run.side_effect = cancel
        job = playtest.Job(request)
        self.assertTrue(job.wait(30))
        self.assertIsInstance(job.error, playtest.Cancelled)
        self.assertFalse((self.folder / "video.mp4").exists())
        self.assertTrue(Path(self.shots[0]["path"]).exists())
