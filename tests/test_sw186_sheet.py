import base64
import hashlib
import html
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import zlib

from studioworkflow import play_sheet, playtest

if __package__:
    from .test_playtest import black_png
else:
    from test_playtest import black_png


def png_chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))


class PlaySheetTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.image = self.root / "preview.png"
        self.data = black_png(2)
        self.image.write_bytes(self.data)
        self.output = self.root / "review.html"

    def test_self_contained_html_escapes_both_caption_and_alt_text(self):
        label = 'Ação "><script>alert(1)</script> & B'
        result = play_sheet.render([self.image], self.output, labels=[label])
        digest = hashlib.sha256(self.data).hexdigest()
        self.assertEqual(result["format"], "html")
        self.assertEqual((result["frames"], result["columns"], result["omitted"]), (1, 1, 0))
        self.assertEqual(result["images"], [{"label": label, "width": 2, "height": 2, "sha256": digest}])
        page = self.output.read_text(encoding="utf-8")
        self.assertIn('alt="' + html.escape(label) + '"', page)
        self.assertEqual(page.count(html.escape(label)), 2)
        self.assertNotIn("<script>", page)
        self.assertNotIn(str(self.root), page)
        self.assertIn("default-src 'none'", page)
        self.assertIn("data:image/png;base64," + base64.b64encode(self.data).decode("ascii"), page)
        self.assertIn(digest, page)

    def test_invalid_arguments_do_not_publish(self):
        for labels in ([], "title", [None], ["  "], ["a\nb"], ["a" * 161], ["a", "b"]):
            with self.subTest(labels=labels), self.assertRaises(ValueError):
                play_sheet.render([self.image], self.output, labels=labels)
        for columns in (True, 0, 9, 1.5):
            with self.subTest(columns=columns), self.assertRaises(ValueError):
                play_sheet.render([self.image], self.output, columns=columns)
        for paths in ([], [self.image] * 101, [self.image.with_suffix(".jpg")]):
            with self.subTest(count=len(paths)), self.assertRaises(ValueError):
                play_sheet.render(paths, self.output)
        with self.assertRaises(ValueError):
            play_sheet.render([self.image], self.image)
        self.assertEqual(self.image.read_bytes(), self.data)
        self.assertFalse(self.output.exists())

    def test_bad_second_png_never_leaves_a_partial_sheet(self):
        other = self.root / "other.png"
        bad_crc = self.data[:-1] + bytes([self.data[-1] ^ 1])
        animated = self.data[:33] + png_chunk(b"acTL", struct.pack(">II", 2, 0)) + self.data[33:]
        for data in (b"<svg/>", self.data[:-12], bad_crc, self.data + b"trailing", animated):
            other.write_bytes(data)
            with self.subTest(size=len(data)), self.assertRaisesRegex(ValueError, "PNG"):
                play_sheet.render([self.image, other], self.output)
            self.assertFalse(self.output.exists())

    def test_out_of_bounds_dimensions_with_valid_header_checksum(self):
        for width in (0, 4097):
            header = png_chunk(b"IHDR", struct.pack(">I", width) + self.data[20:29])
            self.image.write_bytes(self.data[:8] + header + self.data[33:])
            with self.subTest(width=width), self.assertRaises(ValueError):
                play_sheet.render([self.image], self.output)
            self.assertFalse(self.output.exists())

    def test_individual_and_total_byte_limits(self):
        for limit, size in (("MAX_PNG", len(self.data) - 1), ("MAX_INPUT", 2 * len(self.data) - 1)):
            with self.subTest(limit=limit), mock.patch.object(play_sheet, limit, size):
                with self.assertRaises(ValueError):
                    play_sheet.render([self.image, self.image], self.output)
                self.assertFalse(self.output.exists())

    def test_hard_linked_input_is_refused(self):
        alias = self.root / "alias.png"
        try:
            alias.hardlink_to(self.image)
        except OSError as error:
            self.skipTest(str(error))
        with self.assertRaises(ValueError):
            play_sheet.render([alias], self.output)
        self.assertFalse(self.output.exists())

    def capture(self, *frames):
        area = playtest.CaptureArea(self.root / ".studio-workflow" / "captures")
        run = area.new_run()
        shots = []
        for frame in frames:
            path = run / f"frame-{frame:03}.png"
            path.write_bytes(black_png(frame))
            shots.append({"frame": frame, "run": run.name, "path": str(path), "game_time": frame / 4})
        job = SimpleNamespace(captures=area, request={}, raise_if_cancelled=mock.Mock())
        return job, {"visual": {"captures": shots}}

    def test_sampled_frames_keep_original_steps_and_never_replace_sheet(self):
        job, report = self.capture(1, 2, 3)
        job.request = {"device": ["Phone"], "steps": [{"capture": True, "times": 3, "optional": True},
                                                       {"wait": 1}, {"capture": True, "times": 2}]}
        report["steps"] = [{"frames": 1}, {"frames": 1}, {"frames": 3}]
        with mock.patch.object(play_sheet, "MAX_IMAGES", 2):
            result = play_sheet.create(job, report)
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["frames"], result["omitted"]), (2, 1))
        self.assertEqual([i["label"] for i in result["images"]],
                         ["Phone · Frame 001 · Step 1 · 0.250 s", "Phone · Frame 003 · Step 3 · 0.750 s"])
        output = job.captures.run / "sheet.html"
        self.assertEqual(Path(result["path"]), output)
        original = output.read_bytes()
        self.assertFalse(play_sheet.create(job, report)["ok"])
        self.assertEqual(output.read_bytes(), original)
        self.assertFalse(list(output.parent.glob(".capture-*.tmp")))

    def test_job_rejects_foreign_or_inconsistent_frame_metadata(self):
        job, report = self.capture(1)
        shot = report["visual"]["captures"][0]
        for change in ({"frame": True}, {"frame": 2}, {"run": "other"}, {"path": str(self.image)}):
            with self.subTest(change=change):
                result = play_sheet.create(job, {"visual": {"captures": [dict(shot, **change)]}})
                self.assertFalse(result["ok"])
                self.assertTrue(result["error"])
                self.assertFalse((job.captures.run / "sheet.html").exists())

    def test_cancellation_propagates_without_publication(self):
        job, report = self.capture(1)
        job.raise_if_cancelled.side_effect = playtest.Cancelled()
        with self.assertRaises(playtest.Cancelled):
            play_sheet.create(job, report)
        self.assertFalse((job.captures.run / "sheet.html").exists())
