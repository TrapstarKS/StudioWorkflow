"""Binary selection shared by the native Play, profiler and API tests."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import binaries, playtest


OVERRIDE = binaries.OVERRIDES["play_test"]


def native_play_binary():
    """Only an absent optional build can skip. Qualification requires zero skips."""
    candidate = os.environ.get(OVERRIDE)
    try:
        binary = playtest.play_binary()
    except RuntimeError as error:
        # cargo_binary also raises RuntimeError for invalid paths and damaged packages.
        if not candidate and str(error).startswith("play_test is not built;"):
            raise unittest.SkipTest("play_test is not built") from None
        raise
    binary = Path(binary)
    if candidate and binary != Path(candidate):
        raise RuntimeError(f"The executable specified by {OVERRIDE} was not selected")
    source = OVERRIDE if candidate else "Discovered play_test"
    if not binary.is_absolute():
        raise RuntimeError(f"{source} must be an absolute path")
    if not binary.is_file():
        raise RuntimeError(f"{source} does not point to an existing regular file")
    if not os.access(binary, os.X_OK):
        raise RuntimeError(f"{source} lacks execute permission")
    return binary.resolve(strict=True)


class PlayBinarySelectionTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.binary = self.root / "Versão local" / binaries.file_name("play_test")
        self.binary.parent.mkdir()
        self.binary.touch()
        self.access = self.enterContext(mock.patch.object(os, "access", return_value=True))
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))
        self.installed = self.enterContext(mock.patch.object(binaries.prebuilt, "installed", return_value=None))
        self.enterContext(mock.patch.object(binaries.prebuilt, "host_target", return_value=None))
        self.built = self.enterContext(mock.patch.object(binaries, "built", return_value=None))
        self.search = self.enterContext(mock.patch.object(playtest, "on_path", return_value=None))

    def required(self):
        try:
            return native_play_binary()
        except unittest.SkipTest as error:
            self.fail(f"Unexpected skip during binary selection: {error}")

    def test_optional_lookup_skips_only_when_all_sources_are_absent(self):
        for env in ({}, {OVERRIDE: ""}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                with self.assertRaisesRegex(unittest.SkipTest, "play_test is not built"):
                    native_play_binary()
                with mock.patch.object(playtest, "on_path", return_value=self.binary):
                    self.assertEqual(self.required(), self.binary)

    def test_automatic_selection_checks_the_package_and_rejects_an_unusable_build(self):
        self.installed.return_value = self.binary
        self.assertEqual(self.required(), self.binary)
        self.installed.assert_called_once_with(self.binary.name, fresh=True)
        self.built.assert_not_called()
        self.installed.return_value = None
        self.built.return_value = (self.binary, 0)
        self.access.return_value = False
        with self.assertRaisesRegex(RuntimeError, "execute permission"):
            self.required()
        self.search.assert_not_called()

    def test_integrity_and_unexpected_errors_stop_discovery(self):
        for reason in ("Cannot verify play_test: SHA-256 mismatch", "lookup failed: play_test is not built; retry"):
            with self.subTest(reason=reason):
                self.installed.side_effect = RuntimeError(reason)
                with self.assertRaises(RuntimeError) as failure:
                    self.required()
                self.assertIs(failure.exception, self.installed.side_effect)
        self.built.assert_not_called()
        self.search.assert_not_called()

    def test_explicit_selection_precedes_the_package_and_must_match(self):
        other = self.root / self.binary.name
        other.touch()
        self.installed.return_value = other
        os.environ[OVERRIDE] = str(self.binary)
        self.assertEqual(self.required(), self.binary)
        self.installed.assert_not_called()
        with mock.patch.object(playtest, "play_binary", return_value=other), \
                self.assertRaisesRegex(RuntimeError, "was not selected"):
            self.required()
        with mock.patch.object(playtest, "play_binary", side_effect=RuntimeError("play_test is not built; retry")), \
                self.assertRaisesRegex(RuntimeError, "is not built"):
            self.required()

    def test_invalid_overrides_fail_before_launch_without_fallback(self):
        for path in ("play_test", " ", self.root, self.root / "missing"):
            with self.subTest(path=path), mock.patch.dict(os.environ, {OVERRIDE: str(path)}), \
                    self.assertRaisesRegex(RuntimeError, OVERRIDE):
                self.required()
        os.environ[OVERRIDE] = str(self.binary)
        self.access.return_value = False
        with self.assertRaisesRegex(RuntimeError, OVERRIDE + " lacks execute permission"):
            self.required()
        self.access.assert_called_once_with(self.binary, os.X_OK)
        self.installed.assert_not_called()
        self.built.assert_not_called()
        self.search.assert_not_called()
