import base64
from copy import deepcopy
from pathlib import Path
import re
import struct
import tempfile
import unittest
from unittest import mock
import zlib

from studioworkflow import play_assets, play_quality, play_sheet, playtest


def png(comment=b""):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"tEXt", b"Comment\0" + comment)
            + chunk(b"IDAT", zlib.compress(b"\0\0")) + chunk(b"IEND", b""))


class QualitySamples(unittest.TestCase):
    def test_overflow_ids_stay_visible_without_collecting_their_details(self):
        icon = {"kind": "image", "asked": "rbxassetid://9", "where": "Hud/Icon"}
        shots = [
            {"frame": 1, "missing_ui": [icon], "missing_visible": [{"id": 21, "where": "Extra.Hud"}],
             "missing": {"visible": [7, {"id": 20, "where": "Extra.World"}],
                         "assets": {"mesh": {"pending": [7, 22]}}}},
            {"frame": 2, "missing_ui": [dict(icon), dict(icon, asked="23", where="Extra.Ui")],
             "missing": {"assets_from_frame": 1, "visible": [{"id": 7, "where": "World.Sign"}]}},
            {"frame": 3, "missing_visible": [{"id": 7, "where": "Private.Token"}]},
        ]
        failures = [{"id": 20, "visible_in_captures": []}, {"id": 21, "kind": "sound"},
                    {"id": 22}, {"id": 23}, {"id": 7, "reason": "http_403"},
                    {"id": 30, "visible_in_captures": []}, {"id": 31}]
        report = {"visual": {"frames": 3, "captures": shots}, "asset_report": {"failed": failures}}
        original = deepcopy(report)
        with mock.patch.object(play_quality, "MAX_SAMPLES", 2), \
                mock.patch.object(play_assets, "_public_path", wraps=play_assets._public_path) as check:
            quality = play_quality.describe(report)
        self.assertEqual(report, original)
        self.assertEqual(check.call_args_list, [mock.call("Hud.Icon"), mock.call("World.Sign"),
                                                mock.call("Private.Token")])
        self.assertEqual(quality["assets"], {
            "visible": [{"id": 9, "kind": "image", "where": "Hud/Icon"},
                        {"id": 7, "kind": "mesh", "reason": "http_403", "where": "World.Sign"}],
            "background": [{"id": 30}], "unknown": [{"id": 31}], "truncated": True,
        })
        self.assertEqual(quality["frames"][0]["missing_visible"], 3)
        self.assertEqual(quality["frames"][1]["missing_ui"], 2)

    def test_repeated_assets_at_sample_limit_are_not_truncated(self):
        ids = list(range(1, play_quality.MAX_SAMPLES + 1))
        shots = [{"frame": 2, "missing": {"visible": ids}}, {"frame": 1, "missing": {"visible": ids[::-1]}}]
        result = play_quality.describe({"visual": {"frames": 2, "captures": shots}})
        self.assertFalse(result["assets"]["truncated"])
        self.assertEqual([row["id"] for row in result["assets"]["visible"]], ids)
        self.assertEqual([row["frame"] for row in result["frames"]], [1, 2])


class SheetBlocks(unittest.TestCase):
    def test_multiple_pngs_keep_exact_bytes_across_blocks(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        first, second = root / "first.png", root / "second.png"
        small, large = png(), png(b"a" * (256 * 1024))
        first.write_bytes(large)
        second.write_bytes(small)
        output = root / "sheet.html"
        with mock.patch.object(base64, "b64encode", wraps=base64.b64encode) as encode:
            play_sheet.render([first, second], output)
        self.assertLess(max(len(call.args[0]) for call in encode.call_args_list), len(large))
        encoded = re.findall(rb'data:image/png;base64,([^"]+)"', output.read_bytes())
        self.assertEqual(encoded, [base64.b64encode(large), base64.b64encode(small)])

    def test_short_reads_keep_padding_at_the_end_of_each_png(self):
        for size in (1, 3, 5, 8, 11):
            with self.subTest(size=size):
                document = play_sheet._Document()
                document.png(b"1234567")
                document.text(" | ")
                document.png(b"89")
                blocks = []
                while block := document.read(size):
                    self.assertLessEqual(len(block), size)
                    blocks.append(block)
                self.assertEqual(b"".join(blocks), b"MTIzNDU2Nw== | ODk=")

    def test_cancellation_during_encoding_cleans_up_the_temporary_file(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        source, output = root / "image.png", root / "sheet.html"
        source.write_bytes(png())
        job = mock.Mock()
        encode = base64.b64encode

        def cancel(data):
            job.raise_if_cancelled.side_effect = playtest.Cancelled()
            return encode(data)

        with mock.patch.object(base64, "b64encode", side_effect=cancel), self.assertRaises(playtest.Cancelled):
            play_sheet._write([source], output, ["Image"], 1, job=job)
        self.assertFalse(output.exists())
        self.assertFalse(list(root.glob(".capture-*.tmp")))


if __name__ == "__main__":
    unittest.main()
