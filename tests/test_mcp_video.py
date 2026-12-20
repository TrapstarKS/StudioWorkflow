"""Video recording through the MCP server: the 60 fps request, long renders, refusals with their numbers,
cancellation and polling. Disposable folders and a mocked Play host only."""

import json
import threading
import unittest
from copy import deepcopy
from pathlib import Path

from studioworkflow import mcp, play_video, playtest

from test_mcp_concurrency import PlayCase, until


LONG = {"capture": {"video": True, "fps": 60, "duration": 21.6}}
ASKED = {"requested_frames": 1296, "requested_fps": 60, "game_seconds": 21.6}
FILM = {"video": True, "fps": 60}
# Five ordinary PNGs beside a one-second video: frames 1 to 5 and 6 to 65 of one run.
STILLS = {"capture": True, "times": 5}
CLIP = {"capture": dict(FILM), "times": 60}
MIXED = {"requested_frames": 60, "requested_fps": 60, "game_seconds": 1.0, "requested_png_files": 65}


def movie(folder, frames=1296, fps=60, **changes):
    """The video block the host reports for an MP4 it verified."""
    seconds = frames / fps
    video = {"ok": True, "requested_fps": fps, "requested_frames": frames, "captured_frames": frames,
             "simulation_hz": 60, "simulation_fps": fps, "simulation_seconds": seconds, "start_tick": 17,
             "end_tick": 17 + round(seconds * 60), "render_wall_seconds": frames / 25, "render_fps": 25.0,
             "encode_wall_seconds": 3.2, "verification_wall_seconds": 0.4, "path": str(Path(folder) / "video.mp4"),
             "frames": frames, "fps": fps, "duration_seconds": seconds,
             "verification": {"source": "ffprobe", "time_base": "1/15360", "frames": frames, "fps": fps,
                              "duration_seconds": seconds}}
    video.update(changes)
    return video


def shot(folder, frame):
    return {"run": folder.name, "frame": frame, "game_time": round((16 + frame) / 60, 6),
            "path": str(folder / f"frame-{frame:03}.png"), "width": 1280, "height": 720,
            "simulation_tick": 16 + frame, "video_index": frame, "video_step": 1}


def finished(folder, frames=1296):
    """The short report of a recording, as the host shortens it."""
    return {"ok": True, "summary": "1 step passed", "stopped": "steps done",
            "steps": [{"i": 1, "ok": True, "capture": True, "times": frames, "frames": frames}],
            "visual": {"mode": "play", "frames": frames, "captures": [shot(folder, 1), shot(folder, frames)],
                       "captures_omitted": frames - 2, "missing": {}, "comparison_counts": {},
                       "directory": str(folder), "png_pattern": "frame-%03d.png", "video_fps": 60,
                       "video_frames": frames},
            "video": movie(folder, frames), "log": str(folder / "report.json")}


class VideoCase(PlayCase):
    def record(self, seconds, steps=None, **fields):
        arguments = {"file": "p.rbxl", "seconds": seconds, "mode": "play", "device": "1280x720",
                     "steps": deepcopy([LONG] if steps is None else steps), "wait": 0, **fields}
        return self.play(**arguments)

    def entered(self, count=1):
        for _ in range(count):
            self.assertTrue(self.stage.entered.acquire(timeout=10), "the run is inside Play")

    def folder(self, seconds):
        sent = next(request for request in self.stage.requests if request["seconds"] == seconds)
        return Path(sent["capture_dir"])

    def write_frames(self, folder, first, last):
        for frame in range(first, last + 1):
            (folder / f"frame-{frame:03}.png").touch()

    def nothing_started(self):
        self.assertFalse(self.stage.requests)
        self.assertFalse(mcp.PLAYS)
        self.assertFalse(mcp.PLAY_STARTING)
        self.assertFalse((self.root / ".studio-workflow").exists(), "no capture folder was made")


class LongRecordingTests(VideoCase):
    def test_a_60_fps_recording_reaches_the_host_whole(self):
        reply = self.record(1)
        self.assertIs(reply["running"], True)
        self.assertEqual(reply["video"], {**ASKED, "png_files": 0})
        self.assertIn(mcp.RECORDING_NOTE.strip(), reply["note"])
        self.assertIn(reply["run_id"], reply["note"])
        self.entered()
        sent, = self.stage.requests
        self.assertEqual(sent["steps"], [LONG], "neither the rate nor the frame count is touched on the way")
        self.assertEqual((sent["mode"], sent["device"], sent["seconds"]), ("play", "1280x720", 1))
        self.assertNotIn("real_seconds", sent, "the host gives a recording its own real-time default")
        self.assertEqual(playtest.default_real_seconds(sent), playtest.MAX_REAL_SECONDS)
        folder = Path(sent["capture_dir"])
        self.assertEqual(folder.parent, self.root / ".studio-workflow" / "captures")
        self.assertRegex(folder.name, r"^run-[0-9a-f]{8}$")
        self.assertTrue(folder.is_dir())

    def test_a_frame_count_and_a_source_cadence_are_kept_as_given(self):
        counted = {"capture": dict(FILM), "times": 1296}
        paced = {"capture": {"video": True}, "times": 180, "every": 0.12}
        exact = {"capture": dict(FILM), "times": 60, "every": 1 / 60}
        for seconds, step, frames, rate, length in ((1, counted, 1296, 60, 21.6), (2, paced, 180, 1 / 0.12, 21.6),
                                                    (3, exact, 60, 60, 1)):
            with self.subTest(step=step):
                video = self.record(seconds, [step])["video"]
                self.assertEqual((video["requested_frames"], video["png_files"]), (frames, 0))
                self.assertAlmostEqual(video["requested_fps"], rate, places=6)
                self.assertAlmostEqual(video["game_seconds"], length, places=5)
        self.entered(3)
        self.assertEqual({sent["seconds"]: sent["steps"] for sent in self.stage.requests},
                         {1: [counted], 2: [paced], 3: [exact]})

    def test_png_runs_answer_as_before_and_share_a_run_with_a_recording(self):
        stills = [{"capture": True, "times": 100, "every": 0.12}]
        reply = self.record(1, stills)
        self.assertIs(reply["running"], True)
        self.assertNotIn("video", reply)
        self.assertNotIn("Rendering a video", reply["note"])
        mixed = [{"capture": True, "times": 100}, LONG]
        self.assertEqual(self.record(2, mixed)["video"],
                         {**ASKED, "requested_png_files": 1396, "png_files": 0, "video_png_files": 0})
        self.entered(2)
        self.assertEqual({sent["seconds"]: sent["steps"] for sent in self.stage.requests}, {1: stills, 2: mixed})

    def test_a_long_render_is_polled_and_the_finished_recording_answers_short(self):
        run_id = self.record(1)["run_id"]
        self.entered()
        folder = self.folder(1)
        for other in ("report.jsonl", "frame-1.png", "frame-00001.png", "frame-002.png.tmp", "video.mp4"):
            (folder / other).touch()
        written = 0
        for upto in (300, 1296):
            self.write_frames(folder, written + 1, upto)
            written = upto
            poll = self.play(run_id=run_id, wait=0)
            self.assertEqual((poll["running"], poll["run_id"]), (True, run_id))
            self.assertEqual(poll["video"], {**ASKED, "png_files": upto})
            self.assertNotIn("folder", poll["video"])
        self.assertFalse(mcp.PLAYS[run_id].done.is_set(), "a poll never waits for the render")
        report = finished(folder)
        expected = deepcopy(report)
        self.stage.results[1] = report
        self.stage.release(1)
        answer = self.play(run_id=run_id, wait=10)
        self.assertEqual(answer, expected, "a verified recording gets no warning")
        video = answer["video"]
        self.assertEqual((video["path"], video["frames"], video["duration_seconds"]),
                         (str(folder / "video.mp4"), 1296, 21.6))
        self.assertEqual((video["requested_fps"], video["fps"], video["requested_frames"], video["captured_frames"]),
                         (60, 60, 1296, 1296))
        self.assertLess(len(mcp.render(answer)), 6000)
        self.assertFalse(mcp.PLAYS)

    def test_the_whole_report_of_1296_frames_is_paged_by_run_id(self):
        run_id = self.record(1, report="full")["run_id"]
        self.entered()
        folder = self.folder(1)
        report = finished(folder)
        report["visual"]["captures"] = [dict(shot(folder, frame), ms={"total": 40}) for frame in range(1, 1297)]
        del report["visual"]["captures_omitted"]
        expected = deepcopy(report)
        self.stage.results[1] = report
        self.stage.release(1)
        first = self.play(run_id=run_id, wait=10, report="full")
        self.assertIs(first["truncated"], True)
        self.assertEqual((first["ok"], first["video"], first["log"]), (True, expected["video"], expected["log"]))
        self.assertEqual(first["visual"]["capture_count"], 1296)
        self.assertEqual(first["visual"]["first_and_last"],
                         [str(folder / "frame-001.png"), str(folder / "frame-1296.png")])
        text = mcp.render(first)
        self.assertLess(len(text), 6000)
        self.assertEqual(json.loads(text), first)
        pages, offset = [], first["next_offset"]
        while offset is not None:
            page = self.play(run_id=run_id, report_offset=offset)
            text = mcp.render(page)
            self.assertLessEqual(len(text), mcp.MAX_OUTPUT)
            self.assertEqual(json.loads(text), page)
            pages.append(page["report_json"])
            offset = page["next_offset"]
        self.assertGreater(len(pages), 4)
        self.assertEqual(json.loads("".join(pages)), expected, "no frame is left out of the paged report")
        with self.assertRaisesRegex(mcp.ToolError, "No play test"):
            self.play(run_id=run_id)

    def test_the_preview_keeps_the_video_verdict_when_its_details_are_long(self):
        whole = movie("run-0a1b2c3d")
        self.assertEqual(mcp.play_preview({"ok": True, "video": whole})["video"], whole)
        long = movie("run-0a1b2c3d", note="x" * mcp.PREVIEW_VALUE)
        self.assertEqual(mcp.play_preview({"ok": True, "video": long})["video"],
                         {key: long[key] for key in mcp.VIDEO_FIELDS if key in long})
        failed = {"ok": False, "requested_fps": 60, "requested_frames": 1296, "captured_frames": 40,
                  "error": "FFmpeg unavailable. Install FFmpeg with libx264 on the local PATH. PNGs kept.",
                  "note": "x" * mcp.PREVIEW_VALUE}
        brief = mcp.play_preview({"ok": False, "video": failed})["video"]
        self.assertEqual(brief, {key: failed[key] for key in mcp.VIDEO_FIELDS if key in failed})
        self.assertEqual((brief["ok"], brief["error"]), (False, failed["error"]))
        self.assertNotIn("video", mcp.play_preview({"ok": True, "video": "x" * mcp.PREVIEW_VALUE * 2}))


class MixedRecordingTests(VideoCase):
    """Ordinary PNGs and a video in one run share a folder and a numbering: the files of the video are counted
    apart, and no count of files ends a run."""

    def polled(self, run_id):
        poll = self.play(run_id=run_id, wait=0)
        self.assertEqual((poll["running"], poll["run_id"]), (True, run_id))
        json.dumps(poll)  # the names that tell the files apart never reach the answer
        return poll

    def test_ordinary_pngs_are_not_counted_as_frames_of_the_video(self):
        reply = self.record(1, [STILLS, CLIP])
        self.assertEqual(reply["video"], {**MIXED, "png_files": 0, "video_png_files": 0})
        run_id = reply["run_id"]
        self.entered()
        folder = self.folder(1)
        # Frames written, every PNG, the video's own: the five stills come first and are no part of the video.
        for upto, files, own in ((5, 5, 0), (37, 37, 32), (65, 65, 60)):
            with self.subTest(written=upto):
                self.write_frames(folder, 1, upto)
                poll = self.polled(run_id)
                self.assertEqual(poll["video"], {**MIXED, "png_files": files, "video_png_files": own})
                self.assertIn(mcp.MIXED_RECORDING_NOTE.strip(), poll["note"])
                self.assertNotIn(mcp.RECORDING_NOTE.strip(), poll["note"])
        # Every file is there and the run still plays: the report, not a count, says when the video is done.
        self.assertFalse(mcp.PLAYS[run_id].done.is_set())

    def test_more_pngs_than_the_video_asks_for_is_not_a_finished_video(self):
        asked = {"requested_frames": 5, "requested_fps": 60, "game_seconds": round(5 / 60, 6),
                 "requested_png_files": 105}
        run_id = self.record(1, [{"capture": True, "times": 100}, {"capture": dict(FILM), "times": 5}])["run_id"]
        self.entered()
        folder = self.folder(1)
        self.write_frames(folder, 1, 102)
        self.assertEqual(self.polled(run_id)["video"], {**asked, "png_files": 102, "video_png_files": 2})
        # Files the plan does not name count as files, never as frames of the video, and no count is cut.
        for stray in ("frame-0101.png", "frame-200.png", "frame-1700.png"):
            (folder / stray).touch()
        self.write_frames(folder, 103, 105)
        self.assertEqual(self.polled(run_id)["video"], {**asked, "png_files": 108, "video_png_files": 5})
        self.assertFalse(mcp.PLAYS[run_id].done.is_set())

    def test_the_numbers_of_the_plan_decide_whose_a_file_is(self):
        run_id = self.record(1, [CLIP, STILLS])["run_id"]
        self.entered()
        folder = self.folder(1)
        self.write_frames(folder, 1, 10)
        self.assertEqual(self.polled(run_id)["video"], {**MIXED, "png_files": 10, "video_png_files": 10})
        self.write_frames(folder, 61, 65)  # the stills that follow the video
        self.assertEqual(self.polled(run_id)["video"], {**MIXED, "png_files": 15, "video_png_files": 10})

    def test_a_video_alone_answers_as_before(self):
        alone = {"requested_frames": 60, "requested_fps": 60, "game_seconds": 1.0}
        reply = self.record(1, [CLIP])
        self.assertEqual(reply["video"], {**alone, "png_files": 0})
        self.entered()
        folder = self.folder(1)
        for upto in (32, 60):
            with self.subTest(written=upto):
                self.write_frames(folder, 1, upto)
                poll = self.polled(reply["run_id"])
                self.assertEqual(poll["video"], {**alone, "png_files": upto})
                self.assertIn(mcp.RECORDING_NOTE.strip(), poll["note"])
                self.assertNotIn("ordinary PNGs", poll["note"])
        self.assertFalse(mcp.PLAYS[reply["run_id"]].done.is_set())

    def test_without_a_count_of_its_own_files_nothing_measures_the_video(self):
        asked = mcp.video_request({"file": "p.rbxl", "steps": [STILLS, CLIP]})
        self.assertEqual({key: asked[key] for key in MIXED}, MIXED)
        self.assertEqual(asked["video_files"], frozenset(f"frame-{number:03}.png" for number in range(6, 66)))
        unread = mcp.recording_progress({**asked, "folder": str(self.root / "no-such-run")})
        self.assertEqual(unread, MIXED)
        self.assertEqual(mcp.recording_note(unread), mcp.UNSPLIT_RECORDING_NOTE)
        # A recording that does not say which files are the video's gets no count of them.
        folder = self.root / "run"
        folder.mkdir()
        self.write_frames(folder, 1, 65)
        unnamed = mcp.recording_progress({**MIXED, "folder": str(folder)})
        self.assertEqual(unnamed, {**MIXED, "png_files": 65})
        self.assertEqual(mcp.recording_note(unnamed), mcp.UNSPLIT_RECORDING_NOTE)
        self.assertEqual(mcp.recording_progress({**asked, "folder": str(folder)}),
                         {**MIXED, "png_files": 65, "video_png_files": 60})

    def test_each_note_pairs_a_count_with_its_own_total(self):
        alone = "video.png_files counts the frames written so far out of video.requested_frames"
        self.assertIn(alone, mcp.RECORDING_NOTE)
        for note in (mcp.MIXED_RECORDING_NOTE, mcp.UNSPLIT_RECORDING_NOTE):
            self.assertNotIn(alone, note)
            self.assertIn("every PNG out of video.requested_png_files", note)
        self.assertIn("video.video_png_files counts the video's own files written so far out of "
                      "video.requested_frames", mcp.MIXED_RECORDING_NOTE)
        self.assertIn("nothing here measures the video", mcp.UNSPLIT_RECORDING_NOTE)
        self.assertNotIn("video_png_files", mcp.UNSPLIT_RECORDING_NOTE)
        for progress in (ASKED, {**ASKED, "png_files": 3}):
            self.assertEqual(mcp.recording_note(progress), mcp.RECORDING_NOTE)
        self.assertEqual(mcp.recording_note({**MIXED, "png_files": 9, "video_png_files": 4}),
                         mcp.MIXED_RECORDING_NOTE)


class StepConflictTests(VideoCase):
    def refused(self, steps, **fields):
        with self.assertRaises(mcp.ToolError) as refusal:
            self.record(1, steps, **fields)
        self.nothing_started()
        return str(refusal.exception)

    def test_an_fps_and_an_every_that_disagree_are_refused_with_their_numbers(self):
        said = self.refused([{"capture": dict(FILM), "times": 180, "every": 0.12}])
        for part in ("capture.fps conflicts with every", "Step 1: fps=60 takes a frame every 0.0166667 s of game time",
                     "every=0.12 takes 8.33333 a second", "repeated, dropped or interpolated",
                     "Remove every to record 60 frames a second", "remove fps to keep the cadence of every"):
            self.assertIn(part, said)
        later = self.refused([{"wait": 1}, {"capture": dict(FILM, fps=30), "times": 30, "every": 0.5}])
        self.assertIn("Step 2: fps=30 takes a frame every 0.0333333 s of game time", later)
        self.assertIn("every=0.5 takes 2 a second", later)

    def test_a_refusal_carries_the_numbers_of_the_request(self):
        cases = (
            ([{"capture": dict(FILM, fps=61)}],
             ("between 0.1 and 60", "Step 1: Play advances 60 times per second of game time", "fps=60 or less")),
            ([{"capture": dict(FILM, duration=0.125)}],
             ("whole frame count", "Step 1: 0.125 s at 60 fps is 7.5 frames",
              "times=7 or times=8 in place of duration")),
            ([{"capture": dict(FILM, duration=0.01)}], ("is 0.6 frames", "Give the step times=1 in place of duration")),
            ([{"capture": dict(FILM, duration=31)}],
             ("This asks for 1860 frames, 1860 of video over 31 s of game time", "at most 1800 frames and 30 s")),
            ([{"capture": dict(FILM), "times": 1801}], ("1801 frames, 1801 of video over 30.0167 s",)),
            ([{"capture": dict(FILM, duration=20)}] * 2, ("2400 frames, 2400 of video over 40 s",)),
            ([{"capture": True, "times": 100}, {"capture": dict(FILM, duration=29)}],
             ("1840 frames, 1740 of video over 29 s",)),
            ([{"capture": True, "times": 101}],
             ("at most 100 captures per run. PNG-only capture steps stay at 100 frames a run",
              '{"capture": {"video": true, "fps": 60, "duration": 2}}', "up to 1800 frames (30 s at 60 fps)")),
            ([{"capture": True, "times": 60}, {"capture": True, "times": 41}], ("PNG-only capture steps stay at 100",)),
        )
        for steps, parts in cases:
            with self.subTest(steps=steps):
                said = self.refused(steps)
                for part in parts:
                    self.assertIn(part, said)

    def test_what_the_host_already_says_stands_alone(self):
        clip = dict(FILM, duration=1)
        alone = (
            ([{"capture": clip, "times": 60}], "never both"),
            ([{"capture": clip}, {"capture": dict(clip, fps=30)}], "Use one capture.fps"),
            ([{"capture": clip}, {"wait": 1}, {"capture": clip}], "Keep video steps adjacent"),
            ([{"capture": dict(clip, compare={"run": "run-0a1b2c3d", "frame": 1})}], "without compare"),
            ([{"capture": clip, "optional": True}], "non-optional"),
            ([{"capture": {"fps": 60, "duration": 1}}], "require video=true"),
            ([{"capture": dict(clip, path="movie.mp4")}], "known camera options"),
            ([{"capture": dict(clip, video="yes")}], "capture.video must be boolean"),
        )
        for steps, said in alone:
            with self.subTest(steps=steps):
                message = self.refused(steps)
                self.assertIn(said, message)
                for added in ("Step 1:", "This asks for", "PNG-only"):
                    self.assertNotIn(added, message)

    def test_a_recording_needs_one_isolated_copy_one_device_and_play(self):
        for fields, said in (({"players": 2}, "one simulated player"), ({"device": ["phone", "pc"]}, "single device"),
                             ({"mode": "edit"}, "mode=play"), ({"allow_http": True}, "without HTTP"),
                             ({"file": None}, "captures need file"), ({"fps": 60}, "Unsupported play_test field"),
                             ({"video": True}, "Unsupported play_test field")):
            with self.subTest(fields=fields):
                self.assertIn(said, self.refused(None, **fields))

    def test_a_poll_cannot_carry_capture_steps(self):
        for action in ({}, {"cancel": True}, {"report_offset": 0}):
            with self.subTest(action=action), self.assertRaisesRegex(mcp.ToolError, "only available when starting"):
                self.record(1, run_id="run-" + "0" * 24, **action)
        self.nothing_started()

    def test_advice_reads_any_request_without_failing(self):
        odd = [None, 1, {"capture": None}, {"capture": {"video": True, "fps": True, "duration": float("nan")}},
               {"capture": {"video": True, "fps": 1e308, "duration": 1e308}},
               {"capture": {"video": True}, "times": 10 ** 400}, {"capture": True, "times": float("inf")},
               {"capture": {"video": True, "fps": 0}, "every": 0}, {"capture": {"video": 1, "fps": 61}},
               {"capture": True, "times": 10 ** 400}, {"capture": {"video": True, "fps": "60", "duration": "1"}}]
        for steps in (None, "steps", 7, {}, [], odd):
            with self.subTest(steps=steps):
                self.assertEqual(mcp.capture_advice(steps), "")
        self.assertEqual(mcp.capture_advice([LONG]), "", "a valid recording needs no advice")
        self.assertEqual(mcp.capture_advice([{"capture": True, "times": 100}, LONG]), "")


class VideoHintTests(unittest.TestCase):
    FAILED = {"ok": False, "requested_fps": 60, "requested_frames": 1296,
              "error": "Incomplete video frame sequence. Check the failed step and Play time limits. PNGs kept."}

    def hints(self, report):
        report = deepcopy(report)
        mcp.play_hints(report)
        return report.get("hints", [])

    def test_a_run_without_an_mp4_certifies_no_rate(self):
        for captured in (512, 0):
            with self.subTest(captured=captured):
                report = {"ok": False, "video": dict(self.FAILED, captured_frames=captured)}
                self.assertEqual(self.hints(report),
                                 [mcp.VIDEO_FAILED_HINT, mcp.VIDEO_SAMPLES_HINT.format(got=captured, asked=1296)])
        for captured in (1296, 1297, None, True, "512", -1, 5.0):
            with self.subTest(captured=captured):
                report = {"ok": False, "video": dict(self.FAILED, captured_frames=captured)}
                self.assertEqual(self.hints(report), [mcp.VIDEO_FAILED_HINT])
        recovered = {"ok": False, "partial": True, "log_incomplete": True,
                     "visual": {"directory": "run-0a1b2c3d", "frames_at_last_step": None},
                     "video": {"ok": False, "requested_fps": 60.0, "requested_frames": 1296,
                               "error": "Incomplete Play report. No video created. Check the remaining PNGs."}}
        self.assertEqual(self.hints(recovered), [mcp.VIDEO_FAILED_HINT])
        self.assertEqual(self.hints({"video": {"error": "no verdict at all"}}), [mcp.VIDEO_FAILED_HINT])
        for said in ("certifies no frame rate", "video.error", "repeated, dropped or interpolated"):
            self.assertIn(said, mcp.VIDEO_FAILED_HINT)
        short = mcp.VIDEO_SAMPLES_HINT.format(got=512, asked=1296)
        for said in ("512 of the 1296 frames", "real_seconds", "shorter duration"):
            self.assertIn(said, short)

    def test_a_measured_rate_other_than_the_requested_is_said(self):
        whole = movie("run")
        self.assertEqual(self.hints({"ok": True, "video": whole}), [])
        self.assertEqual(self.hints({"ok": True, "video": dict(whole, requested_fps=60.0000001)}), [])
        halved = movie("run", frames=648, fps=30, requested_fps=60, requested_frames=1296)
        self.assertEqual(self.hints({"ok": True, "video": halved}),
                         [mcp.VIDEO_RATE_HINT.format(frames=648, fps=30, asked=1296, wanted=60)])
        self.assertIn("648 frames at 30 fps, not the 1296 frames at 60 fps", self.hints({"video": halved})[0])
        dropped = dict(whole, frames=1295)
        self.assertEqual(self.hints({"ok": True, "video": dropped}),
                         [mcp.VIDEO_RATE_HINT.format(frames=1295, fps=60, asked=1296, wanted=60)])
        for video in ({"ok": True, "path": "video.mp4", "frames": 90, "fps": 60}, dict(whole, frames=True),
                      dict(whole, requested_fps="60"), dict(whole, fps=None), dict(whole, requested_frames=None)):
            with self.subTest(video=video):
                self.assertEqual(self.hints({"ok": True, "video": video}), [])

    def test_missing_assets_are_said_beside_a_complete_mp4(self):
        video = movie("run")
        self.assertEqual(self.hints({"ok": False, "render_incomplete": True, "video": video}),
                         [mcp.ASSET_GUEST_HINT, mcp.VIDEO_ASSETS_HINT])
        reasons = {"http_403": {"count": 2, "samples": [], "truncated": False}}
        authorized = {"ok": False, "asset_auth": "studio", "asset_access": {"reasons": reasons},
                      "render_incomplete": True, "video": video}
        self.assertEqual(self.hints(authorized), [mcp.ASSET_403_HINT.format(count=2), mcp.VIDEO_ASSETS_HINT])
        self.assertEqual(self.hints({"assets_failed": 3, "video": video}), [mcp.VIDEO_ASSETS_HINT])
        self.assertEqual(self.hints({"assets_failed": 0, "render_incomplete": False, "video": video}), [])
        self.assertEqual(self.hints({"assets_failed": 3, "visual": {"frames": 1}}), [mcp.ASSET_GUEST_HINT],
                         "a PNG run is told about its assets as before")
        self.assertEqual(self.hints({"render_incomplete": True, "video": dict(self.FAILED)}),
                         [mcp.ASSET_GUEST_HINT, mcp.VIDEO_FAILED_HINT])
        for said in ("every frame at its rate", "asset_note", "boxes"):
            self.assertIn(said, mcp.VIDEO_ASSETS_HINT)


class FailedRecordingTests(VideoCase):
    def test_a_recording_that_ran_out_of_samples_says_so_in_its_short_answer(self):
        run_id = self.record(1)["run_id"]
        self.entered()
        folder = self.folder(1)
        report = finished(folder)
        report.update(ok=False, stopped="time cap", failed_step=1)
        report["video"] = {"ok": False, "requested_fps": 60.0, "requested_frames": 1296, "captured_frames": 512,
                           "error": "Incomplete video frame sequence. Check the failed step and Play time limits. "
                                    "PNGs kept."}
        self.stage.results[1] = report
        self.stage.release(1)
        answer = self.play(run_id=run_id, wait=10)
        self.assertIs(answer["ok"], False)
        self.assertEqual(answer["hints"],
                         [mcp.VIDEO_FAILED_HINT, mcp.VIDEO_SAMPLES_HINT.format(got=512, asked=1296)])
        self.assertNotIn("path", answer["video"])
        self.assertEqual((answer["video"]["requested_fps"], answer["video"]["captured_frames"]), (60, 512))
        self.assertNotIn("fps", answer["video"], "no measured rate is made up for a file that does not exist")

    def test_a_host_failure_reaches_the_caller_of_that_recording_only(self):
        failing, playing = self.record(1)["run_id"], self.record(2)["run_id"]
        self.entered(2)
        self.stage.failures[1] = ValueError("Video requires a host-created run under .studio-workflow/captures")
        self.stage.release(1)
        with self.assertRaisesRegex(mcp.ToolError, "host-created run"):
            self.play(run_id=failing, wait=10)
        self.assertEqual(list(mcp.PLAYS), [playing])
        self.assertEqual(self.play(run_id=playing, wait=0)["video"], {**ASKED, "png_files": 0})


class IsolatedCancelTests(VideoCase):
    def test_cancelling_one_recording_leaves_the_other_four_runs_alone(self):
        self.assertGreaterEqual(mcp.MAX_PROJECT_PLAYS, 5)
        doomed, kept = self.record(1)["run_id"], self.record(2)["run_id"]
        plain = [self.launch(seconds) for seconds in (3, 4, 5)]
        self.entered(5)
        folders = [self.folder(1), self.folder(2)]
        self.assertNotEqual(*folders)
        for folder in folders:
            (folder / "frame-001.png").write_bytes(b"png")
        for guess in ("run-" + "0" * 24, doomed[:-1], doomed.upper(), "last"):
            with self.subTest(guess=guess), self.assertRaises(mcp.ToolError):
                self.play(run_id=guess, cancel=True, wait=0)
        self.assertFalse(any(job.cancelled for job in mcp.PLAYS.values()))
        reply = self.play(run_id=doomed, cancel=True)
        self.assertEqual((reply["cancelled"], reply["run_id"]), (True, doomed))
        self.assertNotIn("video", reply)
        self.assertEqual(set(mcp.PLAYS), {kept, *plain})
        self.assertFalse(any(job.cancelled or job.done.is_set() for job in mcp.PLAYS.values()))
        self.assertEqual(self.play(run_id=kept, wait=0)["video"], {**ASKED, "png_files": 1})
        for folder in folders:
            self.assertEqual((folder / "frame-001.png").read_bytes(), b"png", "captured frames are not removed")
        with self.assertRaisesRegex(mcp.ToolError, "No play test"):
            self.play(run_id=doomed, cancel=True)
        again = self.record(6)["run_id"]
        self.entered()
        self.assertNotIn(self.folder(6), folders)
        self.stage.release(2, 3, 4, 5, 6)
        for run_id, seconds in ((again, 6), (kept, 2), *zip(plain, (3, 4, 5))):
            self.assertEqual(self.play(run_id=run_id, wait=10), {"ok": True, "label": seconds})
        self.assertFalse(mcp.PLAYS)
        self.assertFalse(mcp.PLAY_STARTING)

    def test_dropping_a_poll_does_not_stop_the_recording(self):
        client = self.client()
        run_id = client.answer(client.play(file="p.rbxl", seconds=1, mode="play", device="1280x720",
                                           steps=[LONG], wait=0))["run_id"]
        poll = client.play(run_id=run_id, wait=30)
        until(lambda: self.calls.waiting == 1)
        self.calls.cancel(poll)  # what the stdin reader does with notifications/cancelled
        until(lambda: not self.calls.active)
        job = mcp.PLAYS[run_id]
        self.assertFalse(job.cancelled or job.done.is_set())
        self.assertNotIn(poll, client.replies)
        self.assertEqual(client.answer(client.play(run_id=run_id, wait=0))["video"], {**ASKED, "png_files": 0})
        self.stage.release(1)
        self.assertEqual(client.answer(client.play(run_id=run_id, wait=10)), {"ok": True, "label": 1})


class ConcurrentPollTests(VideoCase):
    def test_polls_of_one_recording_answer_side_by_side_and_one_takes_the_report(self):
        run_id = self.record(1)["run_id"]
        self.entered()
        (self.folder(1) / "frame-001.png").touch()
        seen, outcomes, ready = [], [], threading.Barrier(4)

        def look():
            ready.wait(10)
            seen.append(self.play(run_id=run_id, wait=0))

        def read():
            try:
                outcomes.append(self.play(run_id=run_id, wait=10))
            except mcp.ToolError as error:
                outcomes.append(str(error))

        lookers = [threading.Thread(target=look) for _ in range(4)]
        for thread in lookers:
            thread.start()
        for thread in lookers:
            thread.join(15)
        self.assertEqual([poll["video"] for poll in seen], [{**ASKED, "png_files": 1}] * 4)
        self.assertTrue(all(poll["running"] and poll["run_id"] == run_id for poll in seen))
        self.assertFalse(mcp.PLAYS[run_id].cancelled)
        readers = [threading.Thread(target=read) for _ in range(4)]
        for thread in readers:
            thread.start()
        self.stage.release(1)
        for thread in readers:
            thread.join(15)
        self.assertEqual([outcome for outcome in outcomes if isinstance(outcome, dict)], [{"ok": True, "label": 1}])
        gone = [outcome for outcome in outcomes if isinstance(outcome, str)]
        self.assertEqual(len(gone), 3)
        self.assertTrue(all(text.startswith(f"No play test {run_id}") for text in gone))
        self.assertFalse(mcp.PLAYS)

    def test_other_calls_are_answered_while_a_recording_renders(self):
        client = self.client()
        film = client.play(file="p.rbxl", seconds=1, mode="play", device="1280x720", steps=[LONG], wait=30)
        self.entered()
        until(lambda: self.calls.waiting == 1)
        ping = client.request("ping")
        self.assertEqual(client.reply(ping)["result"], {})

        # The mock can start before the server registers the recording.
        def registered_run_ids():
            with mcp.PLAY_LOCK:
                return tuple(mcp.PLAYS)

        until(registered_run_ids)
        run_id, = registered_run_ids()
        folder = self.folder(1)
        self.write_frames(folder, 1, 40)
        self.assertEqual(client.answer(client.play(run_id=run_id, wait=0))["video"], {**ASKED, "png_files": 40})
        quick = client.answer(client.play(file="p.rbxl", seconds=2, wait=0))["run_id"]
        self.stage.release(2)
        self.assertEqual(client.answer(client.play(run_id=quick, wait=10)), {"ok": True, "label": 2})
        self.assertNotIn(film, client.replies, "the recording is still awaited, and held no other call up")
        report = finished(folder)
        expected = json.loads(json.dumps(report))
        self.stage.results[1] = report
        self.stage.release(1)
        self.assertEqual(client.answer(film), expected)
        self.assertFalse(registered_run_ids())


class RecordingContractTests(unittest.TestCase):
    def test_the_tool_describes_the_recording_request(self):
        play = next(tool for tool in mcp.describe() if tool["name"] == "play_test")
        for said in ('{"capture":{"video":true,"fps":60,"duration":21.6}}', "1296 PNGs", "not the render speed",
                     "never both", "up to 1800 video frames and 30 s", "PNG-only captures stay at 100",
                     "1.5 billion pixels (27 s of 1280x720 at 60 fps)", "fps = 1/every",
                     "no frame is repeated, dropped or interpolated", "600 s maximum", "video.png_files",
                     "it goes with video.requested_png_files",
                     "video.video_png_files counts the video's own out of video.requested_frames",
                     "video.path", "video.error", "requested_fps", "captured_frames", "simulation_fps",
                     "render_fps", "scaled viewport"):
            self.assertIn(said, play["description"])
        fields = play["inputSchema"]["properties"]
        for said in ("video, fps, duration", "up to 100 frames a run", "up to 1800", "every must equal 1/fps"):
            self.assertIn(said, fields["steps"]["description"])
        self.assertIn("600 when a step records video", fields["real_seconds"]["description"])

    def test_the_tool_tells_the_limits_of_png_captures_from_those_of_a_video(self):
        play = next(tool for tool in mcp.describe() if tool["name"] == "play_test")
        for said in ("PNG-only captures stay at 100 a run, with video or not, and count in the 1800",
                     "Video steps are adjacent", "against frame 1 to 100 of its reference",
                     "a PNG-only run keeps the 45 s default",
                     "wait (45 s by default) is how long this call waits, not a limit of the run",
                     "default 45 s, or 600 s when a step records video; max 600"):
            self.assertIn(said, play["description"])
        fields = play["inputSchema"]["properties"]
        for said in ("A run holds up to 1800 frames and 30 s of video in all, its PNG-only frames (still up to 100) "
                     "included", "Video steps are adjacent and take no compare", "in a run that records no video"):
            self.assertIn(said, fields["steps"]["description"])
        self.assertIn("default 45, also for PNG-only captures, or 600 when a step records video; max 600",
                      fields["real_seconds"]["description"])
        self.assertIn("for PNG and video runs alike", fields["wait"]["description"])
        self.assertEqual((fields["wait"]["default"], fields["wait"]["maximum"]), (45, 600))
        for option in ("video", "fps", "duration"):
            self.assertNotIn(option, fields, "they belong inside steps[].capture")

    def test_the_host_keeps_the_limits_the_tool_tells_apart(self):
        def clip(frames, fps=60):
            return {"capture": {"video": True, "fps": fps}, "times": frames}

        still = {"capture": True, "times": 100}
        self.assertEqual((playtest.MAX_CAPTURES, playtest.REAL_SECONDS, mcp.PLAY_WAIT_SECONDS), (100, 45, 45))
        self.assertEqual(play_video.schedule(clip(1700)), (1700, 60.0))
        self.assertIsNone(play_video.schedule(still))
        # The 1800 frames of a run include its PNG-only captures.
        self.assertEqual(play_video.plan([still, clip(1700)], {1: (100, None), 2: (1700, None)}).total, 1800)
        self.assertEqual(play_video.plan([clip(1800)], {1: (1800, None)}).total, 1800)
        with self.assertRaisesRegex(ValueError, "at most 1800 frames including ordinary captures"):
            play_video.plan([still, clip(1701)], {1: (100, None), 2: (1701, None)})
        with self.assertRaisesRegex(ValueError, "exceeds 30 seconds"):
            play_video.plan([clip(901, 30)], {1: (901, None)})
        with self.assertRaisesRegex(ValueError, "Keep video steps adjacent"):
            play_video.plan([clip(10), still, clip(10)], {1: (10, None), 2: (100, None), 3: (10, None)})

    def test_the_described_limits_are_the_hosts(self):
        self.assertEqual((play_video.MAX_FRAMES, play_video.HZ, playtest.MAX_CAPTURES, playtest.MAX_REAL_SECONDS),
                         (1800, 60, 100, 600))
        self.assertEqual(play_video.MAX_PIXELS, 1_500_000_000)
        self.assertLessEqual(1296 * 1280 * 720, play_video.MAX_PIXELS, "21.6 s of 720p at 60 fps fits one run")
        self.assertEqual(play_video.MAX_PIXELS // (1280 * 720) // 60, 27)
        self.assertEqual(play_video.schedule(LONG), (1296, 60.0))
        self.assertEqual(playtest.default_real_seconds({"steps": [LONG]}), 600)
        self.assertEqual(playtest.default_real_seconds({"steps": [{"capture": True}]}), playtest.REAL_SECONDS)
        self.assertEqual(mcp.video_request({"file": "p.rbxl", "steps": [LONG]}), ASKED)
        self.assertIsNone(mcp.video_request({"file": "p.rbxl", "steps": [{"capture": True}]}))
        self.assertIsNone(mcp.video_request({"file": "p.rbxl"}))

    def test_progress_counts_frame_files_by_name_only(self):
        self.assertEqual(mcp.recording_progress({**ASKED, "folder": str(Path(__file__).parent / "no-such-run")}), ASKED)
        self.assertEqual(mcp.recording_progress(dict(ASKED)), ASKED)
        for name, counted in (("frame-001.png", True), ("frame-1296.png", True), ("frame-12.png", False),
                              ("frame-00001.png", False), ("frame-001.png.tmp", False), ("xframe-001.png", False),
                              ("frame-001.PNG", False), ("video.mp4", False)):
            with self.subTest(name=name):
                self.assertEqual(bool(mcp.FRAME_FILE.fullmatch(name)), counted)


if __name__ == "__main__":
    unittest.main()
