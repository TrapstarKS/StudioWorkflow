"""Small ZIP fixtures with synthetic executable headers. Nothing is launched."""

from dataclasses import asdict, replace
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

from studioworkflow import binaries, packages, prebuilt


def sha(data):
    return hashlib.sha256(data).hexdigest()


PE = b"MZ" + bytes(58) + (64).to_bytes(4, "little") + b"PE\0\0\x64\x86" + bytes(16) + b"\x02\0\x0b\x02"
ARM = b"\xcf\xfa\xed\xfe\x0c\0\0\x01" + bytes(4) + b"\x02" + bytes(19)
INTEL = ARM[:4] + b"\x07" + ARM[5:]
ELF = b"\x7fELF\x02\x01\x01" + bytes(9) + b"\x03\0\x3e\0" + bytes(44)
ARM_ELF = ELF[:18] + b"\xb7\0" + ELF[20:]


class PrebuiltTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "Área de testes"
        self.root.mkdir()
        self.archive = self.root / "Ferramentas locais.zip"
        self.manifest = self.root / "Confiança local.json"
        self.download = self.enterContext(mock.patch("urllib.request.urlopen"))
        self.clock = self.enterContext(mock.patch.object(prebuilt, "time")).monotonic
        self.clock.return_value = 1000
        self.enterContext(mock.patch("subprocess.Popen", side_effect=AssertionError("unexpected process")))
        # Without SYSTEMROOT the OpenSSL of Python 3.14 has no random numbers on Windows.
        kept = {name: value for name, value in os.environ.items() if name.upper() == "SYSTEMROOT"}
        self.enterContext(mock.patch.dict(os.environ, kept, clear=True))
        self.enterContext(mock.patch.object(sys, "prefix", str(self.root / ".venv")))
        self.enterContext(mock.patch.object(prebuilt, "__version__", "1.1.0"))
        self.host = self.enterContext(mock.patch.object(prebuilt, "host_target", return_value="windows-x64"))
        self.stderr = self.enterContext(mock.patch.object(sys, "stderr", io.StringIO()))

    def bundle(self, target="windows-x64", *, header=None, extra=(), omit=None, link=None, core=False):
        self.host.return_value = target
        if header is None:
            header = {"windows-x64": PE, "macos-arm64": ARM, "macos-x64": INTEL, "linux-x64": ELF}[target]
        release = prebuilt.Manifest(prebuilt.__version__, target, "", None)
        names = release.names + (prebuilt.tool_names(target, prebuilt.OPTIONAL) if core else ())
        hashes = {}
        with zipfile.ZipFile(self.archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            for name in names:
                data = header + name.encode()
                hashes[name] = sha(data)
                if name == omit:
                    continue
                if name == link:
                    info = zipfile.ZipInfo(name)
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
                    bundle.writestr(info, data)
                else:
                    bundle.writestr(name, data)
            for name in extra:
                bundle.writestr(name, b"extra")
        data = self.archive.read_bytes()
        self.download.return_value = io.BytesIO(data)
        return replace(release, sha256=sha(data), files=hashes)

    def trust(self, release):
        data = json.dumps(asdict(release)).encode()
        self.manifest.write_bytes(data)
        os.environ[prebuilt.MANIFEST_ENV] = str(self.manifest)
        os.environ[prebuilt.PIN_ENV] = sha(data)

    def publish_fixture(self):
        release = replace(self.bundle(extra=("../bad", "extra.exe", "NOTICE.txt")), files=None)
        self.enterContext(mock.patch.dict(prebuilt.RELEASES, {("1.1.0", "windows-x64"): release}))
        return release

    def publish(self, version, **options):
        """Setup of `version` finds this release pinned, as after `pip install` of that version."""
        self.enterContext(mock.patch.object(prebuilt, "__version__", version))
        self.enterContext(mock.patch.object(binaries, "file_name", side_effect=lambda name: name + ".exe"))
        release = self.bundle(**options)
        self.enterContext(mock.patch.dict(prebuilt.RELEASES, {(version, "windows-x64"): release}))
        return release

    def legacy_windows_layout(self, release):
        self.enterContext(mock.patch.object(binaries, "file_name", side_effect=lambda name: name + ".exe"))
        legacy = Path(sys.prefix) / "studioworkflow-bin" / release.sha256
        legacy.mkdir(parents=True)
        contents = {name: PE + name.encode() for name in release.names}
        for name, data in contents.items():
            (legacy / name).write_bytes(data)
        return legacy, contents

    def timed_response(self, *, opening=0, chunk_size=64, seconds_per_chunk=0, eof=0):
        response = self.download.return_value
        read = response.read

        def connect(url, timeout, context):
            self.clock.return_value += opening
            return response

        def read1(size):
            self.assertTrue(0 < size <= 1024 * 1024)
            data = read(min(size, chunk_size))
            self.clock.return_value += seconds_per_chunk if data else eof
            return data

        self.download.side_effect = connect
        response.read1 = mock.Mock(side_effect=read1)
        response.read = mock.Mock(side_effect=AssertionError("expected a progress read"))
        return response

    def test_windows_110_pin_and_version_selection(self):
        release = prebuilt.selected("windows-x64")
        self.assertEqual(release.sha256, "1b78b3208612f1407044abee3f2eed6faace0c2ea7465df4e053eb5ea815d024")
        self.assertTrue(release.url.endswith("/v1.1.0/StudioWorkflow-windows-x64.zip"))
        with mock.patch.object(prebuilt, "__version__", "unreleased"):
            self.assertIsNone(prebuilt.selected("windows-x64"))

    def test_bad_local_overrides_stop_setup_even_with_a_pinned_windows_release(self):
        release = prebuilt.selected("windows-x64")
        self.enterContext(mock.patch.object(prebuilt, "install", side_effect=AssertionError("unexpected install")))
        for variable, value, message in ((prebuilt.ZIP_ENV, "relative.zip", "absolute path"),
                                         (prebuilt.MANIFEST_ENV, str(self.manifest), "trusted"),
                                         (prebuilt.PIN_ENV, "a" * 64, "absolute")):
            with self.subTest(variable=variable), mock.patch.dict(os.environ, {variable: value}), \
                    mock.patch.object(sys, "stderr", io.StringIO()) as errors:
                with self.assertRaises(SystemExit) as failure:
                    prebuilt.main([])
                self.assertEqual(failure.exception.code, 1)
                self.assertIn(message, errors.getvalue())
                self.assertFalse(prebuilt.directory(release).exists())
        self.download.assert_not_called()

    def test_verified_download_only_extracts_known_names_and_reuses_installation(self):
        release = self.publish_fixture()
        response = self.timed_response(opening=2, seconds_per_chunk=1)
        prebuilt.main([])
        self.assertGreater(response.read1.call_count, 2)
        self.assertTrue(response.closed)
        self.assertIn("Windows tools ready", self.stderr.getvalue())
        folder = prebuilt.directory(release)
        self.assertEqual({p.name for p in folder.iterdir()}, {*release.names, "checksums.json"})
        self.assertFalse((folder.parent / "bad").exists())
        for name in release.names:
            self.assertEqual(prebuilt.installed(name).read_bytes(), PE + name.encode())
        with mock.patch.object(prebuilt, "_file_hash", wraps=prebuilt._file_hash) as digest:
            prebuilt.main([])
        names = ("studioworkflow-tc.exe", "play_test.exe", "rbx_query.exe", "luau_check.exe")
        self.assertCountEqual(digest.call_args_list, [mock.call(folder / name) for name in names])
        self.download.assert_called_once_with(release.url, timeout=60, context=mock.ANY)

    def test_a_python_without_certificates_downloads_with_those_of_the_system(self):
        release = self.publish("9.0.0")
        with mock.patch("ssl.create_default_context") as create, \
                mock.patch.object(packages, "Path", return_value=mock.Mock(is_file=lambda: True)):
            create.return_value.get_ca_certs.return_value = []
            prebuilt.main([])
        create.return_value.load_verify_locations.assert_called_once_with("/etc/ssl/cert.pem")
        self.download.assert_called_once_with(release.url, timeout=60, context=create.return_value)

    def test_new_installation_with_the_core_needs_one_download_and_no_build(self):
        release = self.publish("9.0.0", core=True)
        self.assertIn("sw_core.exe", release.names)
        prebuilt.main([])
        folder = prebuilt.directory(release)
        self.assertEqual({p.name for p in folder.iterdir()}, set(release.names))
        with mock.patch.object(binaries, "built", side_effect=AssertionError("looked for a local build")):
            self.assertEqual(binaries.core_binary(self.root), (folder / "sw_core.exe", "prebuilt"))
            self.assertEqual(binaries.cargo_binary("play_test", self.root), folder / "play_test.exe")
        prebuilt.main([])
        self.download.assert_called_once_with(release.url, timeout=60, context=mock.ANY)
        (folder / "sw_core.exe").write_bytes(PE + b"damaged")
        with self.assertRaisesRegex(RuntimeError, "SHA-256"):
            binaries.core_binary(self.root)

    def test_package_without_the_core_is_complete(self):
        release = self.publish("9.0.0")
        prebuilt.main([])
        self.assertEqual({p.name for p in prebuilt.directory(release).iterdir()}, set(prebuilt.tool_names("windows-x64")))
        with mock.patch.object(binaries, "built", return_value=None):
            self.assertEqual(binaries.core_binary(self.root), (None, "missing"))

    def test_upgrade_from_161_installs_beside_it_and_goes_back_without_a_download(self):
        old = self.publish("1.6.1")
        prebuilt.main([])
        before = {p: p.read_bytes() for p in prebuilt.directory(old).iterdir()}
        with mock.patch.object(prebuilt, "__version__", "9.0.0"):
            new = self.bundle(core=True)
            with mock.patch.dict(prebuilt.RELEASES, {("9.0.0", "windows-x64"): new}):
                self.assertIsNone(prebuilt.installed("play_test.exe"), "the 1.6.1 tools are not 9.0.0 tools")
                prebuilt.main([])
                self.assertEqual(prebuilt.installed("sw_core.exe"), prebuilt.directory(new) / "sw_core.exe")
        self.assertEqual(self.download.call_count, 2)
        self.assertNotEqual(prebuilt.directory(old), prebuilt.directory(new))
        self.assertEqual({p: p.read_bytes() for p in prebuilt.directory(old).iterdir()}, before)
        prebuilt.main([])
        self.assertEqual(prebuilt.installed("play_test.exe"), prebuilt.directory(old) / "play_test.exe")
        self.assertIsNone(prebuilt.installed("sw_core.exe"))
        self.assertEqual(self.download.call_count, 2)

    def test_a_listed_core_that_is_absent_or_different_installs_nothing(self):
        release = self.publish("9.0.0", core=True, omit="sw_core.exe")
        with self.assertRaisesRegex(ValueError, "exactly one ZIP entry named sw_core.exe"):
            prebuilt.install(release)
        release = self.bundle(core=True)
        changed = replace(release, files={**release.files, "sw_core.exe": sha(b"other")})
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch for sw_core.exe"):
            prebuilt.install(changed, self.archive)
        self.assertEqual(list(prebuilt.directory(release).parent.iterdir()), [])

    def test_a_manifest_cannot_add_other_tools(self):
        release = self.publish("9.0.0", core=True)
        for files in ({**release.files, "helper.exe": "a" * 64}, {**release.files, "sw_core.exe": "bad"},
                      {"sw_core.exe": release.files["sw_core.exe"]}, ["sw_core.exe"], "sw_core.exe", 5):
            with self.subTest(files=files):
                self.trust(replace(release, files=files))
                with self.assertRaisesRegex(ValueError, "exactly the four"):
                    prebuilt.selected("windows-x64")

    def test_files_held_for_a_moment_are_installed_and_a_longer_hold_replaces_nothing(self):
        previous = self.publish("1.6.1")
        prebuilt.main([])
        rename, held = Path.rename, []

        def busy(path, target):
            if held:
                held.pop()
                raise PermissionError(13, "Access is denied")
            return rename(path, target)

        with mock.patch.object(prebuilt, "__version__", "9.0.0"), \
                mock.patch.object(Path, "rename", autospec=True, side_effect=busy), \
                mock.patch.object(prebuilt.time, "sleep"):
            release = self.bundle(core=True)
            parent = prebuilt.directory(release).parent
            held[:] = [None] * 9
            with self.assertRaisesRegex(ValueError, "Nothing was installed or replaced"):
                prebuilt.install(release, self.archive)
            self.assertEqual(list(parent.iterdir()), [prebuilt.directory(previous)])
            held[:] = [None] * 2
            self.assertEqual(prebuilt.install(release, self.archive), prebuilt.directory(release))
        for name in previous.names:
            self.assertEqual(sha((prebuilt.directory(previous) / name).read_bytes()), previous.files[name])

    def test_a_tool_that_stays_open_still_reports_that_nothing_was_installed(self):
        previous = self.publish("1.6.1")
        prebuilt.main([])
        handles = []
        self.addCleanup(lambda: [handle.close() for handle in handles])

        def blocked(path, target):
            if not handles:
                handles.append((path / "play_test.exe").open("rb"))
            raise PermissionError(13, "Access is denied")

        with mock.patch.object(prebuilt, "__version__", "9.0.0"), \
                mock.patch.object(Path, "rename", autospec=True, side_effect=blocked), \
                mock.patch.object(prebuilt.time, "sleep"):
            release = self.bundle(core=True)
            with self.assertRaisesRegex(ValueError, "Nothing was installed or replaced"):
                prebuilt.install(release, self.archive)
            self.assertFalse(prebuilt.directory(release).exists())
        self.assertEqual(prebuilt.installed("play_test.exe"), prebuilt.directory(previous) / "play_test.exe")

    def test_download_without_read1_uses_bounded_reads(self):
        release = self.publish_fixture()
        response = self.download.return_value
        response.read1 = None
        response.read = mock.Mock(wraps=response.read)
        self.assertEqual(prebuilt.install(release), prebuilt.directory(release))
        self.assertGreaterEqual(response.read.call_count, 2)
        for call in response.read.call_args_list:
            self.assertTrue(0 < call.args[0] <= 1024 * 1024)
        self.assertTrue(response.closed)

    def test_late_open_closes_without_reading(self):
        release = self.publish_fixture()
        response = self.timed_response(opening=prebuilt.DOWNLOAD_SECONDS)
        with self.assertRaisesRegex(TimeoutError, "download"):
            prebuilt.install(release)
        response.read1.assert_not_called()
        self.assertTrue(response.closed)
        self.assertEqual(list(prebuilt.directory(release).parent.iterdir()), [])

    def test_late_chunk_is_rejected_before_writing(self):
        self.download.return_value = io.BytesIO(b"late")
        with self.timed_response(seconds_per_chunk=2) as source, io.BytesIO() as dest:
            with self.assertRaisesRegex(TimeoutError, "download"):
                prebuilt._copy(source, dest, prebuilt.LIMIT, deadline=self.clock.return_value + 1)
            self.assertEqual(dest.getvalue(), b"")
            source.read1.assert_called_once()

    def test_progress_does_not_extend_deadline_or_disturb_previous_install(self):
        previous = self.bundle()
        folder = prebuilt.install(previous, self.archive)
        release = self.publish_fixture()
        self.assertNotEqual(release.sha256, previous.sha256)
        response = self.timed_response(opening=30, chunk_size=1, seconds_per_chunk=40)
        with self.assertRaises(SystemExit) as failure:
            prebuilt.main([])
        self.assertEqual(failure.exception.code, 1)
        self.assertIn("300 seconds", self.stderr.getvalue())
        self.assertIn(prebuilt.ZIP_ENV, self.stderr.getvalue())
        self.assertEqual(response.read1.call_count, 7)
        self.assertTrue(response.closed)
        self.assertEqual(list(folder.parent.iterdir()), [folder])
        for name in previous.names:
            self.assertEqual(sha((folder / name).read_bytes()), previous.files[name])

    def test_late_eof_rejects_an_otherwise_complete_download(self):
        release = self.publish_fixture()
        response = self.timed_response(chunk_size=1024 * 1024, eof=prebuilt.DOWNLOAD_SECONDS + 1)
        with mock.patch.object(prebuilt, "_extract") as extract:
            with self.assertRaisesRegex(TimeoutError, "download"):
                prebuilt.install(release)
        self.assertEqual(response.read1.call_count, 2)
        self.assertTrue(response.closed)
        extract.assert_not_called()
        self.assertEqual(list(prebuilt.directory(release).parent.iterdir()), [])

    def test_interrupted_read_closes_and_cleans_staging(self):
        release = self.publish_fixture()
        response = self.timed_response()
        response.read1.side_effect = [b"partial", ConnectionResetError()]
        with self.assertRaises(ConnectionResetError):
            prebuilt.install(release)
        self.assertTrue(response.closed)
        self.assertEqual(list(prebuilt.directory(release).parent.iterdir()), [])

    def test_offline_zip_and_extraction_have_no_download_deadline(self):
        release = self.bundle()
        self.clock.side_effect = AssertionError("unexpected network clock")
        folder = prebuilt.install(release, self.archive)
        self.assertEqual({p.name for p in folder.iterdir()}, set(release.names))
        self.download.assert_not_called()

    def test_local_release_zip_checks_hash_even_with_installed_files(self):
        release = self.publish_fixture()
        prebuilt.main([str(self.archive)])
        self.archive.write_bytes(b"modified")
        with self.assertRaises(SystemExit):
            prebuilt.main([str(self.archive)])
        self.assertIn("SHA-256 mismatch", self.stderr.getvalue())
        self.assertTrue(prebuilt.installed(release.names[0]).is_file())
        self.download.assert_not_called()

    def test_corrupt_download_fails_before_extraction(self):
        release = self.publish_fixture()
        self.download.return_value = io.BytesIO(b"corrupt")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            prebuilt.install(release)
        self.assertFalse(prebuilt.directory(release).exists())

    def test_tampering_and_missing_receipt_stop_reuse_and_discovery(self):
        release = self.publish_fixture()
        folder = prebuilt.install(release)
        tool = folder / "play_test.exe"
        tool.write_bytes(PE + bytes(len(tool.name)))
        with self.assertRaisesRegex(RuntimeError, "SHA-256"):
            prebuilt.installed(tool.name)
        with self.assertRaisesRegex(ValueError, "move"):
            prebuilt.install(release)
        (folder / "checksums.json").unlink()
        with self.assertRaisesRegex(RuntimeError, "checksums.json"):
            prebuilt.installed("luau_check.exe")

    def test_legacy_layout_is_ignored_and_upgrade_installs_beside_it(self):
        release = self.publish_fixture()
        legacy, contents = self.legacy_windows_layout(release)
        contents["play_test.exe"] = PE + b"unverified legacy tool"
        (legacy / "play_test.exe").write_bytes(contents["play_test.exe"])
        current = legacy.parent / "windows-x64" / release.sha256
        build = self.root / "build" / "play_test.exe"
        search = mock.Mock(return_value=self.root / "path" / "play_test.exe")
        with mock.patch.object(binaries, "built", return_value=(build, 1)) as built:
            for name in release.names:
                self.assertIsNone(prebuilt.installed(name))
            self.assertEqual(binaries.cargo_binary("play_test", self.root, search), build)
            search.assert_not_called()
            built.return_value = None
            self.assertEqual(binaries.cargo_binary("play_test", self.root, search), search.return_value)
            search.assert_called_once_with("play_test.exe")
            self.assertFalse(current.exists())

            self.assertEqual(prebuilt.install(release, self.archive), current)
            receipt = current / "checksums.json"
            self.assertEqual(json.loads(receipt.read_bytes()), {name: sha(PE + name.encode()) for name in release.names})
            self.assertEqual((current / "play_test.exe").read_bytes(), PE + b"play_test.exe")
            built.reset_mock()
            search.reset_mock()
            for tool in prebuilt.TOOLS:
                self.assertEqual(binaries.cargo_binary(tool, self.root, search), current / (tool + ".exe"))
            (current / "play_test.exe").write_bytes(b"damaged")
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                binaries.cargo_binary("play_test", self.root, search)
            receipt.unlink()
            with self.assertRaisesRegex(RuntimeError, "checksums.json"):
                binaries.cargo_binary("luau_check", self.root, search)
            built.assert_not_called()
            search.assert_not_called()
        self.assertEqual({p.name: p.read_bytes() for p in legacy.iterdir()}, contents)
        self.download.assert_not_called()

    def test_matching_legacy_bytes_cannot_satisfy_explicit_manifest(self):
        release = self.bundle()
        self.trust(release)
        legacy, contents = self.legacy_windows_layout(release)
        self.assertEqual({name: sha(data) for name, data in contents.items()}, release.files)
        search = mock.Mock(return_value=self.root / "path" / "play_test.exe")
        with mock.patch.object(binaries, "built", return_value=(self.root / "build", 1)) as built:
            with self.assertRaisesRegex(RuntimeError, "have not been installed"):
                binaries.cargo_binary("play_test", self.root, search)
            built.assert_not_called()
            search.assert_not_called()
        self.assertFalse(prebuilt.directory(release).exists())
        self.assertEqual({p.name: p.read_bytes() for p in legacy.iterdir()}, contents)
        self.download.assert_not_called()

    def test_status_probes_share_a_hash_but_execution_rechecks(self):
        release = self.publish_fixture()
        prebuilt.install(release)
        with mock.patch.object(prebuilt, "_file_hash", wraps=prebuilt._file_hash) as digest:
            prebuilt.installed("studioworkflow-tc.exe")
            prebuilt.installed("studioworkflow-tc.exe")
            self.assertEqual(digest.call_count, 1)
            prebuilt.installed("studioworkflow-tc.exe", fresh=True)
            self.assertEqual(digest.call_count, 2)

    def test_explicit_archive_detects_even_a_rewritten_legacy_receipt(self):
        release = self.publish_fixture()
        folder = prebuilt.install(release)
        receipt = folder / "checksums.json"
        files = json.loads(receipt.read_text(encoding="utf-8"))
        (folder / "play_test.exe").write_bytes(b"changed")
        files["play_test.exe"] = sha(b"changed")
        receipt.write_text(json.dumps(files), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            prebuilt.install(release, self.archive)

    def test_no_download_or_fallback_for_explicit_local_manifest(self):
        release = self.bundle("macos-arm64")
        self.trust(release)
        with self.assertRaises(SystemExit):
            prebuilt.main([])
        self.assertIn("local ZIP", self.stderr.getvalue())
        with self.assertRaisesRegex(RuntimeError, "have not been installed"):
            prebuilt.installed("play_test")
        os.environ[prebuilt.ZIP_ENV] = str(self.archive)
        with self.answers():
            prebuilt.main([])
        folder = prebuilt.directory(release)
        for name in release.names:
            self.assertEqual(prebuilt.installed(name), folder / name)
        self.assertEqual(prebuilt.installed("studioworkflow-tc.exe"), folder / "studioworkflow-tc")
        self.assertIsNone(prebuilt.installed("../play_test"))
        self.download.assert_not_called()
        os.environ[prebuilt.PIN_ENV] = ""
        with self.assertRaisesRegex(RuntimeError, "trusted"):
            prebuilt.installed("play_test")

    @unittest.skipIf(os.name == "nt", "POSIX file permissions")
    def test_mac_execute_mode_and_permission_loss(self):
        release = self.bundle("macos-arm64")
        self.trust(release)
        folder = prebuilt.install(release, self.archive)
        for name in release.names:
            self.assertEqual(stat.S_IMODE((folder / name).stat().st_mode), 0o755)
        (folder / "play_test").chmod(0o600)
        with self.assertRaisesRegex(RuntimeError, "execute permission"):
            prebuilt.installed("play_test")

    def test_local_manifest_tamper_version_target_and_file_list(self):
        release = self.bundle("macos-arm64")
        self.trust(release)
        self.manifest.write_bytes(self.manifest.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "manifest SHA-256"):
            prebuilt.selected(release.target)
        for change in (dict(version="other"), dict(target="macos-x64"), dict(files={}), dict(sha256="../bad"),
                       dict(files={**release.files, "play_test": "bad"})):
            with self.subTest(change=change):
                self.trust(replace(release, **change))
                with self.assertRaises(ValueError):
                    prebuilt.selected(release.target)
        self.download.assert_not_called()

    def test_correct_zip_wrong_file_digest_and_no_partial_install(self):
        release = self.bundle()
        bad = replace(release, files={**release.files, "luau_check.exe": sha(b"wrong")})
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch for luau_check.exe"):
            prebuilt.install(bad, self.archive)
        self.assertEqual(list(prebuilt.directory(release).parent.iterdir()), [])

    def test_invalid_members_and_wrong_architecture(self):
        for options in (dict(omit="play_test.exe"), dict(link="play_test.exe"),
                        dict(extra=["PLAY_TEST.EXE"]), dict(header=b""), dict(header=ARM),
                        dict(target="macos-arm64", header=INTEL), dict(target="macos-x64", header=ARM),
                        dict(target="linux-x64", header=PE), dict(target="linux-x64", header=ARM_ELF)):
            with self.subTest(options=options):
                release = self.bundle(**options)
                with self.assertRaises(ValueError):
                    prebuilt.install(release, self.archive)
                self.assertFalse(prebuilt.directory(release).exists())

    def test_download_member_and_uncompressed_limits(self):
        release = self.bundle()
        for limit in ("LIMIT", "MEMBER_LIMIT", "TOTAL_LIMIT"):
            with self.subTest(limit=limit), mock.patch.object(prebuilt, limit, 1):
                with self.assertRaises(ValueError):
                    prebuilt.install(release, self.archive)
                self.assertFalse(prebuilt.directory(release).exists())

    def test_no_venv_never_downloads_or_discovers(self):
        release = self.publish_fixture()
        with mock.patch.object(sys, "base_prefix", sys.prefix):
            with self.assertRaisesRegex(ValueError, "virtual environment"):
                prebuilt.install(release)
            self.assertIsNone(prebuilt.installed("play_test.exe"))
        self.download.assert_not_called()

    def test_explicit_manifest_outside_venv_blocks_probes_builds_and_path(self):
        self.enterContext(mock.patch.object(sys, "base_prefix", sys.prefix))
        read = self.enterContext(mock.patch.object(prebuilt, "_read_json"))
        built = self.enterContext(mock.patch.object(binaries, "built", return_value=(self.root / "build", 1)))
        search = mock.Mock(return_value=self.root / "path")
        path, pin = str(self.manifest), "a" * 64
        for manifest, digest in ((path, ""), ("", pin), (path, pin)):
            env = {prebuilt.MANIFEST_ENV: manifest, prebuilt.PIN_ENV: digest}
            with self.subTest(manifest=bool(manifest), pin=bool(digest)), mock.patch.dict(os.environ, env):
                with self.assertRaisesRegex(RuntimeError, "setup virtual environment"):
                    prebuilt.installed(binaries.file_name("studioworkflow-tc"))
                for name in prebuilt.TOOLS:
                    with self.assertRaisesRegex(RuntimeError, "setup virtual environment") as failure:
                        binaries.cargo_binary(name, self.root, search=search)
                    message = str(failure.exception)
                    self.assertIn(prebuilt.MANIFEST_ENV, message)
                    self.assertIn(prebuilt.PIN_ENV, message)
                    self.assertNotIn(path, message)
                    self.assertNotIn(pin, message)
        read.assert_not_called()
        built.assert_not_called()
        search.assert_not_called()
        self.host.assert_not_called()
        self.download.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_setup_outside_venv_rejects_manifest_before_reading(self):
        os.environ.update({prebuilt.MANIFEST_ENV: str(self.manifest), prebuilt.PIN_ENV: "a" * 64})
        with mock.patch.object(sys, "base_prefix", sys.prefix), mock.patch.object(prebuilt, "_read_json") as read:
            with self.assertRaises(SystemExit) as failure:
                prebuilt.main([])
        self.assertEqual(failure.exception.code, 1)
        self.assertIn("setup virtual environment", self.stderr.getvalue())
        read.assert_not_called()
        self.download.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_no_venv_preserves_overrides_and_ignores_empty_manifest_or_zip_only(self):
        self.enterContext(mock.patch.object(sys, "base_prefix", sys.prefix))
        name = "play_test"
        binary = self.root / binaries.file_name(name)
        search = mock.Mock(return_value=binary)
        with mock.patch.object(binaries, "built", return_value=None) as built:
            settings = ({}, {prebuilt.MANIFEST_ENV: "", prebuilt.PIN_ENV: ""}, {prebuilt.ZIP_ENV: str(self.archive)})
            for env in settings:
                with self.subTest(variables=list(env)), mock.patch.dict(os.environ, env):
                    self.assertIsNone(prebuilt.installed(binary.name))
                    self.assertEqual(binaries.cargo_binary(name, self.root, search=search), binary)
            self.assertEqual(built.call_count, len(settings))
            self.assertEqual(search.call_count, len(settings))
            built.reset_mock()
            search.reset_mock()
            os.environ[prebuilt.PIN_ENV] = "a" * 64
            override = self.root / "override" / binary.name
            os.environ[binaries.OVERRIDES[name]] = str(override)
            self.assertEqual(binaries.cargo_binary(name, self.root, search=search), override)
            built.assert_not_called()
            search.assert_not_called()
        self.download.assert_not_called()

    def answers(self, **wrong):
        """Each tool reports its usage, except those in `wrong`."""
        def run(command, **_):
            answer = wrong.get(Path(command[0]).name.replace("-", "_"), (1, b"no request"))
            if isinstance(answer, Exception):
                raise answer
            return subprocess.CompletedProcess(command, answer[0], b"", answer[1])
        return mock.patch.object(prebuilt.subprocess, "run", side_effect=run)

    def test_mac_tools_are_started_once_before_setup_says_they_are_ready(self):
        self.trust(self.bundle("macos-arm64"))
        with self.answers() as run:
            prebuilt.main([str(self.archive)])
        self.assertEqual([Path(call.args[0][0]).name for call in run.call_args_list], list(prebuilt.TOOLS))
        self.assertIn("macos-arm64 tools ready", self.stderr.getvalue())
        self.assertIn("experimental", self.stderr.getvalue())
        self.assertEqual(prebuilt.installed("rbx_query").name, "rbx_query")

    def test_tools_that_this_mac_does_not_start_leave_setup_running_without_them(self):
        self.trust(self.bundle("macos-arm64"))
        for wrong in ((-6, b"dyld[7]: Symbol not found: _MTLNew\n  Referenced from: x"), (-9, b""), (101, b"panicked"),
                      (1, b"tool: version `GLIBC_2.39' not found"), OSError(86, "Bad CPU type in executable")):
            with self.subTest(wrong=wrong), self.answers(play_test=wrong):
                prebuilt.main([str(self.archive)])
                self.assertIsNone(prebuilt.installed("rbx_query"))
                message = self.stderr.getvalue()
                self.assertNotIn("tools ready", message)
                self.assertIn("play_test: ", message)
                self.assertIn("Setup goes on without them", message)
        self.assertIn("play_test: dyld[7]: Symbol not found: _MTLNew)", message)
        with self.answers():  # a later setup tries again, for example after a macOS update
            prebuilt.main([str(self.archive)])
        self.assertIsNotNone(prebuilt.installed("rbx_query"))

    def test_an_intel_python_on_apple_silicon_is_named(self):
        self.trust(self.bundle("macos-x64"))
        for native in (False, True):
            with self.subTest(native=native), self.answers(), mock.patch.object(prebuilt, "translated", return_value=not native):
                self.stderr.truncate(0)
                prebuilt.main([str(self.archive)])
                self.assertIs("arm64 Python" in self.stderr.getvalue(), not native)

    def test_unpublished_target_warns_and_continues_but_explicit_archive_fails(self):
        windows_only = {("1.1.0", "windows-x64"): prebuilt.WINDOWS_110}
        self.download.side_effect = AssertionError("unexpected download for a different target")
        for target in ("macos-arm64", "macos-x64"):
            with self.subTest(target=target), mock.patch.dict(prebuilt.RELEASES, windows_only, clear=True):
                self.host.return_value = target
                prebuilt.main([])
                self.assertIn(f"No pinned tools for {target}", self.stderr.getvalue())
                self.assertIn("Editing, sync and Studio control work without them", self.stderr.getvalue())
                with self.assertRaises(SystemExit):
                    prebuilt.main([str(self.archive)])
        self.download.assert_not_called()


class TargetTest(unittest.TestCase):
    def test_architecture_is_part_of_target(self):
        for system, machine, target in (("win32", "AMD64", "windows-x64"), ("win32", "ARM64", None),
                                        ("darwin", "arm64", "macos-arm64"), ("darwin", "x86_64", "macos-x64"),
                                        ("linux", "x86_64", "linux-x64"), ("linux", "aarch64", None)):
            with self.subTest(machine=machine, system=system), mock.patch.object(sys, "platform", system), \
                    mock.patch.object(platform, "libc_ver", return_value=("glibc", "2.39")), \
                    mock.patch.object(prebuilt, "_machine", return_value=machine.lower()):
                self.assertEqual(prebuilt.host_target(), target)

    def test_linux_without_glibc_has_no_package(self):
        with mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(prebuilt, "_machine", return_value="x86_64"), \
                mock.patch.object(platform, "libc_ver", return_value=("", "")):
            self.assertIsNone(prebuilt.host_target())
