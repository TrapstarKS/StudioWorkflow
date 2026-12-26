import contextlib
import io
import unittest

from studioworkflow import __main__ as cli, saved_inventory


class CommandGuards(unittest.TestCase):
    def test_short_flags_cannot_confirm_writes(self):
        parser = cli.parser()
        for args in (["studio-publish", "--place", "main"], ["servers-restart", "--place", "main"],
                     ["package-publish", "--place", "main", "--package", "5"],
                     ["package-create", "--file", "a.rbxm", "--name", "A", "--group", "1"],
                     ["studio-fonts"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                self.assertTrue(parser.parse_args([*args, "--confirm"]).confirm)
                with self.assertRaises(SystemExit):
                    parser.parse_args([*args, "--conf"])

    def test_inventory_requires_canonical_names_and_distinct_script_guids(self):
        digest = "a" * 64
        suffix = "~g" + "1" * 32 + ".luau"
        saved_inventory._validate({"Workspace/A%2EB/%C3%A9" + suffix: digest})
        for paths in (["Workspace/%41.luau"], ["Workspace/%FF.luau"], ["Workspace/Name .luau"],
                      ["Workspace/One" + suffix, "Workspace/Two" + suffix]):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                saved_inventory._validate(dict.fromkeys(paths, digest))
