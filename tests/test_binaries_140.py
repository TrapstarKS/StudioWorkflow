"""Offline discovery and native-only repair with disposable artifacts."""

import hashlib
import io
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

from studioworkflow import __version__, binaries, installation, mcp, playtest, prebuilt


ROOT = Path(__file__).resolve().parents[1]
PLAY = "play_test"
OBSERVER = "studioworkflow-tc"
# A release changes these two. Copy the digest from the reviewed ZIP, never from prebuilt.py.
CURRENT_VERSION = "1.8.2"
CURRENT_ZIP_SHA256 = "483638a93b321afc255217fec0eee1fb8c1a415cb1092139b1116a8561864a96"


class NativeToolsTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.home / "local workspace"
        (self.root / ".studio-workflow").mkdir(parents=True)
        self.repo = self.home / "checkout"
        self.target = self.repo / "shared target" / "release"
        self.source = self.repo / "tc/src/main.rs"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"source")
        self.now = int(time.time())
        os.utime(self.source, (self.now - 50,) * 2)
        self.enterContext(mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": "shared target"}, clear=True))
        self.enterContext(mock.patch.object(Path, "home", return_value=self.home))
        for owner in (binaries, mcp):
            self.enterContext(mock.patch.object(owner, "REPOSITORY", self.repo))
        self.enterContext(mock.patch.object(prebuilt, "host_target", return_value=None))
        self.enterContext(mock.patch("subprocess.Popen", side_effect=AssertionError("unexpected launch")))
        self.enterContext(mock.patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")))
        for name in ("update", "configure", "restart_bridge"):
            self.enterContext(mock.patch.object(installation, name, side_effect=AssertionError("workspace change")))

    def tool(self, name, age=0, folder=None):
        path = (folder or self.target) / binaries.file_name(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
        path.chmod(0o700)
        os.utime(path, (self.now - age,) * 2)
        return path

    def test_status_checks_the_two_effective_files_independently(self):
        self.tool(PLAY, 500, self.repo / "tc/target/release")
        play = self.tool(PLAY, 200)
        self.tool(OBSERVER)
        (self.target / binaries.STAMP).write_text(str(self.repo), encoding="utf-8")
        rows = binaries.binary_status()
        self.assertEqual(rows[PLAY]["path"], str(play))
        self.assertEqual(rows[PLAY]["sha256"], hashlib.sha256(play.read_bytes()).hexdigest())
        self.assertGreaterEqual(rows[PLAY]["age_seconds"], 200)
        self.assertIs(rows[PLAY]["stale"], True)
        self.assertIs(rows[OBSERVER]["stale"], False)
        self.assertFalse((self.target.parent / ".studioworkflow-build.lock").exists())

    def test_a_stamp_tracks_each_output_and_backdated_source_changes(self):
        play = self.tool(PLAY, 200)
        self.tool(OBSERVER, 200)
        binaries.stamp()
        self.assertIs(binaries.binary_status()[PLAY]["stale"], False)
        play.write_bytes(b"different")
        rows = binaries.binary_status()
        self.assertEqual(rows[PLAY]["reason"], "changed_output")
        self.assertIs(rows[OBSERVER]["stale"], False)
        self.source.write_bytes(b"changed")
        os.utime(self.source, (self.now - 300,) * 2)
        self.assertEqual(binaries.binary_status()[OBSERVER]["reason"], "changed_source")

    def test_workspace_and_absolute_override_precede_the_package(self):
        staged = playtest.workspace_binary(self.root)
        self.tool(PLAY, 200, staged.parent)
        with mock.patch.object(prebuilt, "installed", side_effect=RuntimeError("bad hash")):
            rows = binaries.binary_status(self.root)
            self.assertEqual(rows[PLAY]["path"], str(staged))
            self.assertIs(rows[PLAY]["stale"], True)
            self.assertEqual(rows[OBSERVER]["reason"], "verification_failed")
            override = self.tool(PLAY)
            os.environ["STUDIOWORKFLOW_PLAY_TEST"] = str(override)
            self.assertEqual(binaries.binary_status(self.root)[PLAY]["path"], str(override))
            os.environ["STUDIOWORKFLOW_PLAY_TEST"] = "relative"
            self.assertEqual(binaries.binary_status(self.root)[PLAY]["reason"], "invalid_override")

    def test_unknown_override_in_wheel_has_no_assumed_version(self):
        self.source.unlink()
        os.environ["STUDIOWORKFLOW_TC"] = str(self.tool(OBSERVER))
        rows = binaries.binary_status()
        self.assertIsNone(rows[OBSERVER]["stale"])
        self.assertEqual(rows[PLAY]["reason"], "missing")

    def test_override_matching_a_trusted_local_pin_is_recognized(self):
        play = self.tool(PLAY, 500)
        os.environ["STUDIOWORKFLOW_PLAY_TEST"] = str(play)
        os.environ[prebuilt.MANIFEST_ENV] = str(self.home / "manifest.json")
        release = mock.Mock(files={play.name: hashlib.sha256(play.read_bytes()).hexdigest()})
        with mock.patch.object(prebuilt, "selected", return_value=release), \
                mock.patch.object(prebuilt, "installed", return_value=None):
            row = binaries.binary_status()[PLAY]
        self.assertEqual(row["source"], "override")
        self.assertEqual(row["reason"], "release_hash")
        self.assertIs(row["stale"], False)

    def test_path_selection_and_foreign_build_stamp(self):
        path = self.tool(PLAY, 300, self.home / "on path")
        os.environ["PATH"] = str(path.parent)
        row = binaries.binary_status()[PLAY]
        self.assertEqual(row["source"], "path")
        self.assertTrue(row["stale"])
        self.tool(PLAY)
        (self.target / binaries.STAMP).write_text(str(self.home / "another checkout"), encoding="utf-8")
        row = binaries.binary_status()[PLAY]
        self.assertEqual(row["reason"], "other_checkout")
        self.assertTrue(row["stale"])

    def test_known_old_hash_beats_a_recent_timestamp(self):
        play = self.tool(PLAY)
        target = "windows-x64" if os.name == "nt" else "macos-arm64"
        old = prebuilt.Manifest("old", target, "", {play.name: hashlib.sha256(play.read_bytes()).hexdigest()})
        with mock.patch.dict(prebuilt.RELEASES, {("old", target): old}), \
                mock.patch.object(prebuilt, "host_target", return_value=target):
            self.assertEqual(binaries.binary_status()[PLAY]["reason"], "older_release")

    def test_repair_uses_a_selected_venv_package_and_reports_shadowing(self):
        release = mock.Mock()
        archive = self.home / "verified.zip"
        os.environ[prebuilt.ZIP_ENV] = str(archive)
        for name in binaries.TC_TOOLS:
            self.tool(name, 200)
        with (mock.patch.object(sys, "prefix", str(self.home / "venv")),
              mock.patch.object(prebuilt, "selected", return_value=release),
              mock.patch.object(prebuilt, "installed", side_effect=lambda name, fresh: self.target / name),
              mock.patch.object(prebuilt, "install", return_value=self.target) as install,
              mock.patch.object(mcp, "rebuild_observer") as rebuild):
            self.assertTrue(installation.update_binaries(self.root)["ok"])
            install.assert_called_once_with(release, archive)
            staged = self.tool(PLAY, 100, playtest.workspace_binary(self.root).parent)
            repair = installation.update_binaries(self.root)
            self.assertFalse(repair["ok"])
            self.assertEqual(repair["blocked"], [PLAY])
            self.assertEqual(staged.read_bytes(), PLAY.encode())
            install.side_effect = ValueError("untrusted details")
            failure = installation.update_binaries(self.root)
            self.assertFalse(failure["ok"])
            self.assertNotIn("untrusted details", str(failure))
            rebuild.assert_not_called()

    def test_repair_requires_source_and_reuses_the_observer_build_gate(self):
        with mock.patch.object(mcp, "rebuild_observer") as build:
            self.assertFalse(installation.update_binaries(self.root)["ok"])
            build.assert_not_called()
            for path in ("pyproject.toml", "tc/Cargo.toml", "tc/Cargo.lock", "tc/src/bin/play_test.rs"):
                (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
                (self.repo / path).touch()
            build.return_value = ("running", 3)
            self.assertTrue(installation.update_binaries(self.root)["rebuilding"])
            build.assert_called_once_with(self.root / ".studio-workflow/tc-build.log")
            build.return_value = ("built", None)
            self.assertFalse(installation.update_binaries(self.root)["ok"])
            self.tool(PLAY)
            self.tool(OBSERVER)
            binaries.stamp()
            self.assertTrue(installation.update_binaries(self.root)["ok"])

    def test_invalid_archive_configuration_never_falls_back_to_cargo(self):
        os.environ[prebuilt.ZIP_ENV] = "relative.zip"
        with mock.patch.object(installation, "_rebuild_tc") as build:
            self.assertFalse(installation.update_binaries(self.root)["ok"])
            build.assert_not_called()

    def test_windows_setup_requires_pins_without_blocking_unreleased_builds(self):
        with (mock.patch.dict(prebuilt.RELEASES, {}, clear=True),
              mock.patch.object(prebuilt, "host_target", return_value="windows-x64"),
              mock.patch.object(prebuilt, "install") as install):
            for version in ("1.6.0", "1.6.1", "1.7.0", "2.0.0", "1.10.0"):
                with (self.subTest(version=version), mock.patch.object(prebuilt, "__version__", version),
                      mock.patch.object(sys, "stderr", io.StringIO()) as errors):
                    with self.assertRaises(SystemExit) as failed:
                        prebuilt.main([])
                    self.assertEqual(failed.exception.code, 1)
                    self.assertIn(f"No pinned tools for windows-x64 in StudioWorkflow {version}", errors.getvalue())
                    self.assertNotIn("Skipping native tools", errors.getvalue())
            for version in ("unreleased", "1.5.0"):
                with (self.subTest(version=version), mock.patch.object(prebuilt, "__version__", version),
                      mock.patch.object(sys, "stderr", io.StringIO()) as errors):
                    prebuilt.main([])
                    self.assertIn("Skipping native tools", errors.getvalue())
            install.assert_not_called()

    def test_each_system_gets_the_package_of_this_version_or_none(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            windows = prebuilt.selected("windows-x64")
            if windows is None:
                self.skipTest("this version has no package yet")
            self.assertEqual((__version__, windows.sha256), (CURRENT_VERSION, CURRENT_ZIP_SHA256))
            self.assertEqual(set(windows.files) - {"sw_core.exe"}, set(prebuilt.tool_names("windows-x64")))
            for target in ("windows-x64", "linux-x64", "macos-arm64"):
                release = prebuilt.selected(target)
                if release is not None:
                    self.assertTrue(release.url.endswith(f"/v{__version__}/StudioWorkflow-{target}.zip"))
            self.assertIsNone(prebuilt.selected("macos-x64"), "nobody builds one yet")

    def test_setup_finds_the_encoder_before_it_changes_the_game(self):
        for script in ("setup.sh", "setup.ps1"):
            text = (ROOT / script).read_text(encoding="utf-8")
            self.assertLess(text.index("encoder_status"), text.index("-m studioworkflow --root"))
