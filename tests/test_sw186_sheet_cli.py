from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import __main__ as cli

if __package__:
    from .test_playtest import black_png
else:
    from test_playtest import black_png


class PlaySheetCommandTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.before = self.root / "before edit.png"
        self.after = self.root / "after.png"
        self.before.write_bytes(black_png(1))
        self.after.write_bytes(black_png(2))
        self.output = self.root / "review.html"

    def invoke(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(["play-sheet", "--root", str(self.root), "--output", self.output.name, *arguments])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_existing_images_in_order_without_play_or_workspace(self):
        with mock.patch.object(cli, "Workspace") as workspace, mock.patch("studioworkflow.playtest.Job") as job:
            code, stdout, stderr = self.invoke("--columns", "1", "--label", "After", "--label", "Before",
                                               str(self.after), self.before.name)
        workspace.assert_not_called()
        job.assert_not_called()
        self.assertEqual((code, stderr), (0, ""))
        result = json.loads(stdout)
        self.assertTrue(result["ok"])
        self.assertEqual(Path(result["path"]).resolve(), self.output.resolve())
        self.assertEqual(result["columns"], 1)
        self.assertEqual([(i["label"], i["width"]) for i in result["images"]], [("After", 2), ("Before", 1)])
        self.assertIn("data:image/png;base64,", self.output.read_text(encoding="utf-8"))
        self.assertEqual(self.before.read_bytes(), black_png(1))
        self.assertEqual(self.after.read_bytes(), black_png(2))
        self.assertFalse((self.root / ".studio-workflow").exists())

    def test_default_layout_and_existing_output_preserved(self):
        code, stdout, stderr = self.invoke(self.before.name, self.after.name)
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)["columns"], 2)
        original = self.output.read_bytes()
        code, stdout, stderr = self.invoke(self.after.name)
        self.assertEqual((code, stdout), (1, ""))
        self.assertTrue(json.loads(stderr)["error"])
        self.assertEqual(self.output.read_bytes(), original)

    def test_rejects_missing_image_or_unmatched_label_without_writing(self):
        for arguments in ((self.before.name, "missing.png"), ("--label", "Only", self.before.name, self.after.name)):
            with self.subTest(arguments=arguments):
                code, stdout, stderr = self.invoke(*arguments)
                self.assertEqual((code, stdout), (1, ""))
                self.assertTrue(json.loads(stderr)["error"])
                self.assertFalse(self.output.exists())

    def test_requires_images_and_an_explicit_output(self):
        for arguments in (["before.png"], ["--output", "review.html"]):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    cli.parser().parse_args(["play-sheet", *arguments])
                self.assertEqual(error.exception.code, 2)
