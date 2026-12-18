"""Save help is available without opening a workspace or contacting Studio."""

import io
import unittest
from unittest import mock

from studioworkflow import __main__ as cli


class SaveHelp(unittest.TestCase):
    def test_save_help_distinguishes_direct_save_status_and_guarded_close(self):
        parser = cli.parser()

        def help_text(*command):
            with mock.patch("sys.stdout", new_callable=io.StringIO) as output, self.assertRaises(SystemExit) as stop:
                parser.parse_args([*command, "--help"])
            self.assertEqual(stop.exception.code, 0)
            return " ".join(output.getvalue().split())

        self.assertIn("save_place on Windows and macOS", help_text())
        save = help_text("studio-save")
        self.assertIn("verified Edit", save)
        self.assertIn("save_place once", save)
        self.assertIn("without waiting for autosave", save)
        self.assertIn("never triggers a retry or fallback", save)
        self.assertIn("lacks save_place, macOS uses File > Save to Roblox", save)
        self.assertIn("Windows fallback checks Team Create autosave once and writes nothing", save)
        self.assertIn("--wait-ready", save)
        self.assertIn("waits only for the Edit inventory", save)
        self.assertIn("script contents by hash", help_text("studio-saved"))
        close = help_text("studio-close")
        self.assertIn("separate approval to save and to close", close)
        self.assertIn("without save_place, Windows may wait up to 300 seconds", close)
        self.assertIn("Reconnecting the observer is a separate action", close)
        self.assertNotRegex(save + " " + close, r"--(?:wait|autosave[-_]wait)(?![\w-])")
