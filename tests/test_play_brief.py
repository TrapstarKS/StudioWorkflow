"""What the default play_test answer leaves out, and how the rest is read."""

import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import mcp, playtest
from studioworkflow.play_brief import brief


def size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def shot(number):
    return {"path": f"frame-{number:03}.png", "width": 1280, "height": 720, "origin": [0, 0], "frame": number,
            "run": "run-12345678", "ms": {"scene": 900}, "ui_pending": 0, "assets_pending": 4, "sky_missing": False,
            "complete": False,
            "view": {"position": [1.0, 2.0, 3.0]}, "missing": {
                "meshes": 90, "textures": 0, "assets": {"mesh": {"HTTP 403": list(range(10**14, 10**14 + 90))}},
                "visible": [{"kind": "mesh", "id": n, "where": f"Workspace.Map.Part{n}"} for n in range(12)]}}


REPORT = {
    "summary": "3/4 steps ok; step 4 failed: no GUI object matches Shop", "time": {"played": 3.0, "real": 1.2}, "ok": False,
    "failed_step": 4, "asset_retry_count": 0, "asset_failures_truncated": False, "assets_failed": 90,
    "steps": [{"i": 1, "wait": 1, "ok": True, "t": 1.5}, {"i": 2, "run": "open()", "ok": True},
              {"i": 3, "run": "return coins()", "ok": True, "value": 0},
              {"i": 4, "click": "Shop", "ok": False, "why": "no GUI object matches Shop"}],
    "visual": {"frames": 2, "journal": {"schema": 1, "write_failed": False}, "captures": [shot(1), shot(2)]},
    "asset_note": "WARNING: 90 asset load failures.", "asset_summary": "90 refused",
    "warnings": ["[kiustudio] Sky is not drawn", "Shop: slow save"],
    "engine_gaps": {"total": 2, "top": ["Sky.SunTextureId x2", "Lighting.X x1"]},
    "hints": ["Assets were requested without an account, so private ones are refused.", "Script.Source needs a capability."],
    "local_scripts": {"changed": [f"Client/{n}.luau" for n in range(8)] + ["+4 more"], "same": 200},
}


class Brief(unittest.TestCase):
    def setUp(self):
        self.seen = set()

    def told(self, topic):
        known = topic in self.seen
        self.seen.add(topic)
        return known

    def test_the_verdict_comes_first_and_every_answer_and_failure_stays(self):
        original = copy.deepcopy(REPORT)
        short, omitted = brief(REPORT, self.told)
        self.assertEqual(REPORT, original)
        self.assertEqual(list(short)[:3], ["ok", "summary", "failed_step"])
        self.assertEqual(short["steps"], REPORT["steps"][2:])
        first, second = short["visual"]["captures"]
        self.assertEqual((first["path"], first["run"], second["path"]), ("frame-001.png", "run-12345678", "frame-002.png"))
        self.assertEqual(first["missing"]["assets"]["mesh"]["HTTP 403"], {"count": 90, "samples": [10**14 + n for n in range(3)]})
        self.assertEqual((len(first["missing"]["visible"]), first["missing"]["visible_omitted"]), (5, 7))
        self.assertEqual((second["missing"], second["complete"]), ("as in frame 1", False))
        self.assertEqual(short["local_scripts"]["changed"][5:], ["+7 more"])
        self.assertLess(size(short), size(REPORT) / 2)
        self.assertEqual(set(omitted), {"steps", "visual", "local_scripts"})

    def test_a_count_of_nothing_and_another_order_are_no_omission(self):
        report = {"ok": False, "summary": "x" * 1300, "steps_skipped": 0, "problems": {"total": 2, "groups": [
            {"level": "warning", "message": "slow"}, {"level": "error", "message": "boom"}]}}
        short, omitted = brief(report, self.told)
        self.assertEqual((omitted, [group["message"] for group in short["problems"]["groups"]]), ([], ["boom", "slow"]))

    def test_what_the_session_heard_is_not_told_again_but_a_new_fact_is(self):
        brief(REPORT, self.told)
        later = dict(REPORT, asset_note="WARNING: 91 asset load failures.",
                     engine_gaps={"total": 3, "top": ["Sky.SunTextureId x9", "Lighting.X x1", "Tool.Grip x1"]})
        short, omitted = brief(later, self.told)
        self.assertEqual(short["hints"], REPORT["hints"][1:], "what explains the failure of this run is always told")
        self.assertEqual(short["warnings"], ["Shop: slow save"])
        self.assertEqual(short["engine_gaps"]["top"], ["Tool.Grip x1"])
        self.assertNotIn("asset_note", short)
        self.assertLessEqual({"asset_note", "hints", "warnings", "engine_gaps"}, set(omitted))

    def test_what_a_picture_lacks_is_told_beside_gaps_the_session_heard(self):
        brief(REPORT, self.told)
        gaps = {**REPORT["engine_gaps"], "not_rendered": [{"class": "ViewportFrame", "visible": 2}],
                "capture": ["The most affected capture omitted 3D content for 2 visible ViewportFrames."]}
        short, omitted = brief(dict(REPORT, engine_gaps=gaps), self.told)
        self.assertEqual(short["engine_gaps"], {key: gaps[key] for key in ("not_rendered", "capture")})
        self.assertIn("engine_gaps", omitted)

    def test_a_frame_that_lacks_something_else_is_not_said_to_equal_the_one_before(self):
        first, second = shot(1), shot(2)
        second["missing"]["visible"][11]["where"] = "Workspace.Map.Door"
        short, _ = brief(dict(REPORT, visual={"frames": 2, "captures": [first, second]}), self.told)
        self.assertEqual(short["visual"]["captures"][1]["missing"]["visible_omitted"], 7)

    def test_small_reports_measurements_and_comparisons_are_whole(self):
        for report in ({"ok": True, "asset_retry_count": 0}, dict(REPORT, perf={"frames": 1}),
                       dict(REPORT, video={"ok": True, "fps": 60}),
                       dict(REPORT, visual={**REPORT["visual"], "comparisons_requested": 1})):
            self.assertEqual(brief(report, self.told), (report, []))


class Answer(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "p.rbxl").touch()
        self.game = SimpleNamespace(root=root, state=root / ".studio-workflow", config={}, place=lambda name=None: "demo")
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.object(mcp, "PLAY_TOPICS", set()))
        self.enterContext(mock.patch.object(playtest, "play_test", side_effect=lambda *_, **__: copy.deepcopy(REPORT)))
        self.addCleanup(mcp.cancel_plays)

    def play(self, **options):
        return mcp.tool_play_test(self.game, options)

    def test_the_rest_is_one_call_away_and_no_run_repeats_for_it(self):
        short = self.play(file="p.rbxl")
        self.assertIn('report="full"', short["note"])
        self.assertEqual(self.play(run_id=short["run_id"]), short)
        with self.assertRaisesRegex(mcp.ToolError, "No play test last"):
            self.play(run_id="last")
        full = self.play(run_id=short["run_id"], report="full")
        self.assertEqual({key: full[key] for key in REPORT if key != "hints"},
                         {key: value for key, value in REPORT.items() if key != "hints"})
        playtest.play_test.assert_called_once()
        self.assertFalse(mcp.PLAYS)
        self.assertNotIn("note", self.play(file="p.rbxl"))

    def test_the_pages_of_the_whole_report_follow_a_short_answer(self):
        long = dict(REPORT, visual={**REPORT["visual"], "captures": [dict(shot(1), missing={"assets": {
            "mesh": {"HTTP 403": list(range(10**14, 10**14 + 9000))}}})]})
        playtest.play_test.side_effect = lambda *_, **__: copy.deepcopy(long)
        for ask in ({"report": "full"}, {"report_offset": 0}):
            run_id = self.play(file="p.rbxl")["run_id"]
            page, text = self.play(run_id=run_id, **ask), ""
            if "report" in ask:
                self.assertEqual((page["truncated"], page["next_offset"]), (True, 0))
                page = self.play(run_id=run_id, report_offset=0)  # as its note says, without report
            while True:
                text += page["report_json"]
                if page["next_offset"] is None:
                    break
                page = self.play(run_id=run_id, report_offset=page["next_offset"])
            self.assertEqual(json.loads(text)["visual"], long["visual"])
            self.assertFalse(mcp.PLAYS)

    def test_a_paged_report_tells_the_errors_of_the_game_and_names_what_it_leaves_out(self):
        rows = [{"level": "error", "count": 1, "message": f"Shop:{n}: boom " + "x" * 900} for n in range(4)]
        for told, errors in (({"problems": {"errors": 4, "warnings": 1, "groups": [
                {"level": "warning", "count": 1, "message": "slow"}, *rows]}}, 4), ({"errors": rows}, None)):
            report = {"ok": True, "summary": "steps done", "output": ["x" * 100] * 900,
                      "kicked": [{"player": "a", "message": "y" * 2000}], **told}
            playtest.play_test.side_effect = lambda *_, **__: copy.deepcopy(report)
            for ask in ({}, {"report": "full"}):
                page = self.play(file="p.rbxl", **ask)
                self.assertTrue(page["truncated"])
                self.assertEqual([row["message"][:12] for row in page["errors"]], [f"Shop:{n}: boom" for n in range(3)])
                self.assertEqual(page.get("problems", {}).get("errors"), errors)
                self.assertLessEqual({"kicked", "output"}, set(page["omitted"]))
                self.assertNotIn("summary", page["omitted"])

    def test_cancelling_a_finished_play_does_not_say_it_was_stopped(self):
        run_id = self.play(file="p.rbxl")["run_id"]
        reply = self.play(run_id=run_id, cancel=True)
        self.assertEqual((reply["cancelled"], reply["discarded"], reply["ok"]), (False, True, False))
        self.assertFalse(mcp.PLAYS)

    def test_an_answer_that_would_not_be_shorter_is_whole(self):
        report = {"ok": True, "summary": "x" * 1300, "steps": [{"i": 1, "wait": 1, "ok": True}]}
        playtest.play_test.side_effect = lambda *_, **__: dict(report)
        self.assertEqual(self.play(file="p.rbxl"), report)
        self.assertFalse(mcp.PLAYS)

    def test_why_ok_is_false_without_a_failed_step_is_told_every_time(self):
        report = {**{key: value for key, value in REPORT.items() if key not in ("failed_step", "hints")},
                  "steps_ok": True, "render_incomplete": True, "steps": [{"i": 1, "wait": 1, "ok": True}] * 9}
        playtest.play_test.side_effect = lambda *_, **__: copy.deepcopy(report)
        for _ in range(2):
            self.assertIn(mcp.PICTURE_ONLY_HINT, self.play(file="p.rbxl")["hints"])

    def test_a_read_report_leaves_before_an_unread_one(self):
        unread = SimpleNamespace(root=self.game.root, done=mock.Mock(), abandoned=False, ended=mcp.time.monotonic() - 9)
        read = SimpleNamespace(**{**vars(unread), "ended": unread.ended + 5, "answered": {}})
        mcp.PLAYS.update(old=unread, new=read)
        with mock.patch.object(mcp, "MAX_PROJECT_REPORTS", 1):
            self.assertEqual(list(mcp.pending_plays()), ["old"])
        mcp.PLAYS.clear()


if __name__ == "__main__":
    unittest.main()
