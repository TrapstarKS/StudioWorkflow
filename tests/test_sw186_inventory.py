import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import __main__ as cli
from studioworkflow import config, observer_save, saved_content, saved_inventory


FLAGS = ("--all-scripts", "--studio-auth", "--version", "7")
SCRIPT = "Workspace/Logic.luau"
SOURCE = b"private test source\r\n"
SHA = hashlib.sha256(SOURCE).hexdigest()


class SavedInventory(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.files = self.root / "studio" / "demo" / "Files"
        self.files.mkdir(parents=True)
        self.args = SimpleNamespace(root=self.root, place="demo", version=7, all_scripts=True, studio_auth=True)
        project = {"places": {"demo": {"place_id": 1}}}
        self.enterContext(mock.patch.object(config, "read_config", return_value=project))
        self.verify = self.enterContext(mock.patch.object(saved_content, "verify", side_effect=AssertionError))
        self.enterContext(mock.patch.object(cli, "saved_status", side_effect=AssertionError))
        self.ask = self.enterContext(mock.patch.object(observer_save, "_ask_versions"))
        self.reply = {"place_id": 1, "version": 7, "scripts": {SCRIPT: SHA}}
        self.ask.return_value = self.reply

    def write(self, path):
        target = self.files / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(SOURCE)

    def command(self, *flags):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--root", str(self.root), "studio-saved", *flags])
        return code, json.loads(out.getvalue() or err.getvalue())

    def test_cli_rejects_partial_authorization_and_mixed_modes_before_dispatch(self):
        invalid = [("--all-scripts", "--version", "7"), ("--studio-auth", "--version", "7"), FLAGS[:2]]
        invalid.extend((*FLAGS[:3], value) for value in ("0", "-1", str(2**53)))
        invalid.extend((*FLAGS, option, value) for option, value in (
            ("--path", SCRIPT), ("--targets", "[]"), ("--sha256", SHA), ("--timeout", "0")))
        with mock.patch.object(saved_inventory, "check") as check:
            for flags in invalid:
                with self.subTest(flags=flags):
                    code, error = self.command(*flags)
                    self.assertEqual(code, 1)
                    self.assertIn("--all-scripts", error["error"])
            check.assert_not_called()

    def test_abbreviated_auth_is_rejected_and_selected_paths_keep_their_existing_reader(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as refused:
            cli.main(["--root", str(self.root), "studio-saved", "--all-scripts", "--studio-a", "--version", "7"])
        self.assertEqual(refused.exception.code, 2)
        self.verify.side_effect = None
        self.verify.return_value = {"ok": True}
        self.assertEqual(self.command("--path", SCRIPT, "--version", "7"), (0, {"ok": True}))
        self.verify.assert_called_once_with(self.root, "demo", [SCRIPT], version=7, sha256=None, targets=None)
        self.ask.assert_not_called()

    def test_direct_calls_also_require_explicit_consent_and_safe_version(self):
        for changes in ({"studio_auth": False}, {"studio_auth": 1}, {"all_scripts": False},
                        {"version": None}, {"version": True}, {"version": 7.0}, {"version": 0},
                        {"version": 2**53}, {"place": "other"}):
            args = SimpleNamespace(**{**vars(self.args), **changes})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                saved_inventory.check(args)
        self.ask.assert_not_called()

    def test_cli_compares_exact_bytes_in_one_version_without_exposing_source(self):
        extra = "ServerScriptService/Boot.server.luau"
        self.write(SCRIPT)
        self.write(extra)
        self.write("Workspace/notes.txt")
        self.reply["scripts"][extra] = SHA
        code, report = self.command(*FLAGS)
        self.assertEqual(code, 0)
        self.assertIs(report["ok"], True)
        self.assertIs(report["read_only"], True)
        self.assertEqual((report["place"], report["place_id"], report["version"]), ("demo", 1, 7))
        self.assertEqual((report["state"], report["matched_count"], report["differences"]), ("match", 2, []))
        self.ask.assert_called_once_with(mock.ANY, "demo", "--version", "7")
        self.assertEqual(self.ask.call_args.args[0].root, self.root)
        for private in ("private test source", "safe_to_close", "receipt_confirmed"):
            self.assertNotIn(private, json.dumps(report))
        self.assertEqual((self.files / SCRIPT).read_bytes(), SOURCE)
        self.assertFalse((self.root / ".studio-workflow").exists())

    def test_difference_limit_preserves_all_counts_and_missing_sides(self):
        self.write(SCRIPT)
        self.write("Workspace/Added.luau")
        self.reply["scripts"] = {SCRIPT: "a" * 64, "Workspace/Deleted.luau": SHA}
        with mock.patch.object(saved_inventory, "MAX_DIFFERENCES", 2):
            code, report = self.command(*FLAGS)
        self.assertEqual(code, 1)
        self.assertIs(report["ok"], False)
        self.assertEqual(report["state"], "mismatch")
        self.assertEqual((report["local_count"], report["saved_count"], report["matched_count"]), (2, 2, 0))
        self.assertEqual((report["changed_count"], report["only_local_count"], report["only_saved_count"]), (1, 1, 1))
        self.assertIs(report["truncated"], True)
        self.assertEqual(report["differences"], [
            {"path": "Workspace/Added.luau", "local_sha": SHA, "saved_sha": None},
            {"path": "Workspace/Deleted.luau", "local_sha": None, "saved_sha": SHA},
        ])

    def assert_unknown(self, report, reason):
        self.assertIs(report["ok"], False)
        self.assertEqual((report["state"], report["reason"]), ("unknown", reason))
        self.assertNotIn("differences", report)
        self.assertNotIn("private", json.dumps(report))

    def test_empty_inventories_fail_cli_and_ambiguous_local_paths_skip_the_reader(self):
        self.reply["scripts"] = {}
        code, report = self.command(*FLAGS)
        self.assertEqual(code, 1)
        self.assert_unknown(report, "empty_inventories")
        self.ask.reset_mock()
        self.write("Workspace/Logic~2.luau")
        self.assert_unknown(saved_inventory.check(self.args), "local_inventory_unverified")
        self.ask.assert_not_called()

    def test_wrong_identity_and_unverified_scripts_cannot_prove_match_or_mismatch(self):
        self.write(SCRIPT)
        for changes in ({"version": 8}, {"version": 7.0}, {"place_id": 2}, {"place_id": True},
                        {"error": "private"}, {"scripts": []}, {"scripts": {SCRIPT: "private"}},
                        {"scripts": {"Workspace/../private.luau": SHA}}, {"scripts": {"Workspace/Logic~2.luau": SHA}},
                        {"scripts": {SCRIPT: SHA, "Workspace/logic.luau": SHA}}):
            self.ask.return_value = {**self.reply, **changes}
            with self.subTest(changes=changes):
                self.assert_unknown(saved_inventory.check(self.args), "saved_inventory_unverified")

    def test_reader_failure_does_not_retry_or_leak_details(self):
        self.write(SCRIPT)
        for error, reason in ((observer_save._Blocked("saved_version_refused"), "saved_version_refused"),
                              (observer_save._Blocked("private"), "saved_inventory_unavailable"),
                              (subprocess.TimeoutExpired("private", 1), "saved_inventory_timeout"),
                              (OSError("private"), "saved_inventory_unverified")):
            with self.subTest(reason=reason):
                self.ask.reset_mock()
                self.ask.side_effect = error
                self.assert_unknown(saved_inventory.check(self.args), reason)
                self.ask.assert_called_once()
