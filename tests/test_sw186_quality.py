from copy import deepcopy
import unittest

from studioworkflow import play_quality


def frame(number, **fields):
    return {"frame": number, "path": f"frame-{number:03}.png", "complete": True, "missing": {},
            "ui_pending": 0, "assets_pending": 0, "fonts_pending": False, "sky_missing": False, **fields}


def refused(asset_id, kind="image", **fields):
    return {"id": asset_id, "kind": kind, "reason": "http_403", "tier": "lazy", **fields}


class FrameQuality(unittest.TestCase):
    def test_complete_frame_can_still_lack_a_thumbnail(self):
        thumbnail = {"kind": "image", "screen": "Hud", "where": "Hud.Face", "reason": "no such thumbnail",
                     "asked": "rbxthumb://type=AvatarHeadShot&id=22"}
        report = {"ok": True, "visual": {"captures": [frame(1), frame(2, missing_ui=[thumbnail])]}}
        original = deepcopy(report)
        quality = play_quality.describe(report)
        self.assertEqual(report, original)
        self.assertEqual(quality["status"], "issues")
        first, second = quality["frames"]
        self.assertEqual(first["status"], "no_issues_reported")
        self.assertEqual(second["status"], "issues")
        self.assertIs(second["renderer_complete"], True)
        self.assertEqual((second["missing_ui"], second["missing_thumbnails"]), (1, 1))
        self.assertEqual(quality["assets"]["visible"], [])

    def test_text_that_was_not_drawn_is_distinct_from_a_substitute_font(self):
        font = {"kind": "font", "screen": "Hud", "where": "Hud.Title", "asked": "rbxassetid://9 700",
                "reason": "no such font family"}
        shots = [frame(1, missing_ui=[dict(font, drawn="SourceSansPro-Regular")]),
                 frame(2, complete=False, missing_ui=[font])]
        first, second = play_quality.describe({"visual": {"captures": shots}})["frames"]
        self.assertEqual(first["font_substitutions"], 1)
        self.assertFalse(first.get("missing_text"))
        self.assertEqual(second["missing_text"], 1)
        self.assertFalse(second.get("font_substitutions"))

    def test_match_world_hud_and_ui_evidence_by_asset_id(self):
        world = {"kind": "mesh", "id": 12, "where": "Workspace.Sign"}
        hud = {"id": 23, "where": "PlayerGui.Hud.Logo", "reason": "http_403"}
        image = {"kind": "image", "asked": "rbxassetid://34", "where": "Board.Icon", "screen": "Board",
                 "reason": "HTTP 403"}
        shot = frame(1, complete=False, missing={"visible": [world]}, missing_visible=[hud], missing_ui=[image])
        failures = [refused(45), refused(34), refused(12, "mesh"), refused(23), refused(56, "sound")]
        report = {"ok": False, "steps_ok": True, "render_incomplete": True, "visual": {"captures": [shot]},
                  "asset_report": {"failed": failures}}
        original = deepcopy(report)
        quality = play_quality.describe(report)
        self.assertEqual(report, original)
        self.assertEqual(quality["frames"][0]["missing_visible"], 2)
        assets = quality["assets"]
        visible = {row["id"]: row for row in assets["visible"]}
        self.assertEqual(set(visible), {12, 23, 34})
        for asset, source in ((12, world), (23, hud), (34, image)):
            self.assertEqual(visible[asset]["where"], source["where"])
            self.assertEqual(visible[asset]["reason"], "http_403")
        self.assertEqual(visible[12]["kind"], "mesh")
        self.assertEqual([row["id"] for row in assets["unknown"]], [45])
        self.assertEqual([row["id"] for row in assets["background"]], [56])

    def test_failure_without_a_frame_does_not_invent_a_picture(self):
        report = {"ok": False, "failed_step": 7, "render_incomplete": True, "visual": {"frames": 0, "captures": []},
                  "asset_report": {"failed": [refused(11, visible_in_captures=[])]}}
        quality = play_quality.describe(report)
        self.assertEqual(quality["status"], "not_captured")
        self.assertEqual(quality["frames"], [])
        self.assertEqual(quality["assets"]["unknown"][0]["id"], 11)
        self.assertEqual(quality["assets"]["background"], [])
        self.assertIs(report["ok"], False)

    def test_missing_frame_and_missing_diagnostics_are_distinct(self):
        visual = {"frames": 3, "captures": [frame(1), {"frame": 3, "path": "frame-003.png"}]}
        quality = play_quality.describe({"visual": visual, "asset_report": {
            "failed": [refused(17, visible_in_captures=[])]}})
        self.assertEqual(quality["assets"]["unknown"][0]["id"], 17)
        rows = quality["frames"]
        self.assertEqual([(row["frame"], row["captured"], row["status"]) for row in rows],
                         [(1, True, "no_issues_reported"), (2, False, "not_captured"), (3, True, "unknown")])

    def test_an_unrelated_failure_keeps_the_strict_verdict(self):
        report = {"ok": False, "steps_ok": True, "render_incomplete": True,
                  "visual": {"captures": [frame(1)]}, "asset_report": {"failed": [refused(73)]}}
        quality = play_quality.describe(report)
        self.assertEqual(quality["frames"][0]["status"], "no_issues_reported")
        self.assertEqual(quality["assets"]["unknown"][0]["id"], 73)
        self.assertIs(report["ok"], False)

    def test_incomplete_evidence_cannot_establish_background_impact(self):
        shot = frame(1, complete=False, assets_pending=4, fonts_pending=True, viewport_frames_not_rendered=2,
                     missing_ui_omitted=3)
        quality = play_quality.describe({"visual": {"captures": [shot]},
                                         "asset_report": {"failed": [refused(8, visible_in_captures=[])]}})
        row, = quality["frames"]
        self.assertTrue(row["limited"])
        self.assertTrue(row["fonts_pending"])
        self.assertEqual((row["assets_pending"], row["viewport_frames_not_rendered"]), (4, 2))
        self.assertEqual(quality["assets"]["unknown"][0]["id"], 8)
        self.assertTrue(quality["assets"]["truncated"])

    def test_each_failed_asset_is_counted_once_and_told_apart_from_what_no_picture_shows(self):
        failed = [{"id": 11, "reason": "HTTP 403", "tries": 900}, {"id": 501, "reason": "HTTP 403", "tries": 970},
                  {"id": 502, "reason": "HTTP 403"}, {"id": 503, "reason": "request failed", "tries": 7}]
        shots = [frame(1), frame(2, complete=False, missing={"meshes": 1, "assets": {"mesh": {"http_403": [11]}}})]
        report = {"assets_failed": 1878, "asset_failure_count": 4, "asset_failures_truncated": False,
                  "steps": [{"frames": 1}, {"frames": 1}, {"frames": 2}], "visual": {"frames": 2, "captures": shots}}
        assets = play_quality.describe(report, failed)["assets"]
        self.assertEqual(assets, {
            "visible": [{"id": 11, "kind": "mesh", "reason": "http_403", "tries": 900, "steps": [3]}],
            "background": [{"reason": "HTTP 403", "assets": 2, "tries": 971},
                           {"reason": "request failed", "assets": 1, "tries": 7}],
            "unknown": [], "truncated": False})
        # A frame that could not list all it lacks proves nothing about the rest.
        shots[0]["missing"] = {"tracking_limit": True}
        assets = play_quality.describe(report, failed)["assets"]
        self.assertEqual((assets["background"], sum(row.get("assets", 0) for row in assets["unknown"])), ([], 3))

    def test_preview_keeps_late_failure_status_without_copying_private_rows(self):
        shots = [frame(1), frame(2), frame(3), frame(4, complete=False, assets_pending=1)]
        failures = [refused(n) for n in range(1, 5)]
        report = {"visual": {"captures": shots}, "asset_report": {"failed": failures},
                  "output": ["private output"], "asset_failures": [refused(12345)]}
        quality = play_quality.describe(report)
        original = deepcopy(quality)
        preview = play_quality.compact(quality)
        self.assertEqual(quality, original)
        self.assertEqual(preview["status"], "issues")
        self.assertEqual(len(preview["frames"]) + preview["frames_omitted"], 4)
        self.assertTrue(preview["assets"]["truncated"])
        self.assertNotIn("private output", str(quality))
        self.assertNotIn("12345", str(quality))


if __name__ == "__main__":
    unittest.main()
