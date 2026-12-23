"""Synthetic candidate archives only. Never run a tool or contact a release service."""

import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

from studioworkflow import binaries, prebuilt

if __package__:
    from .test_prebuilt import ARM, ELF, INTEL, PE, sha
else:
    from test_prebuilt import ARM, ELF, INTEL, PE, sha

SPEC = importlib.util.spec_from_file_location("prepare_prebuilt", Path(__file__).with_name("prepare_prebuilt.py"))
pack = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pack)


def input_stat(**changes):
    return SimpleNamespace(**{"st_mode": stat.S_IFREG | 0o755, "st_dev": 1, "st_ino": 2, "st_nlink": 1,
                              "st_size": 5, "st_mtime_ns": 3, "st_ctime_ns": 4, **changes})


class InputIdentityTest(unittest.TestCase):
    def add(self, path_stats, descriptor_stats, *, host="nt", name="play_test"):
        path = SimpleNamespace(name=name, open=mock.mock_open(read_data=b"input"),
                               lstat=mock.Mock(side_effect=path_stats[1:]))
        system = SimpleNamespace(name=host, fstat=mock.Mock(side_effect=descriptor_stats))
        executable = name not in (pack.LICENSE, pack.NOTICES)
        with mock.patch.object(pack, "os", system), zipfile.ZipFile(io.BytesIO(), "w") as bundle:
            return pack.add_member(bundle, path, path_stats[0], executable)

    def test_windows_accepts_stable_sources_with_different_ctimes(self):
        birth = {"st_birthtime_ns": 6}
        for path_birth, fd_birth in ((birth, birth), (birth, {}), ({}, birth), ({}, {})):
            path = input_stat(**path_birth)
            opened = input_stat(st_ctime_ns=5, st_mode=stat.S_IFREG | 0o644, **fd_birth)
            for name in (*prebuilt.TOOLS, pack.LICENSE, pack.NOTICES):
                with self.subTest(name=name, path=path_birth, descriptor=fd_birth):
                    self.assertEqual(self.add([path] * 3, [opened] * 2, name=name), sha(b"input"))

    def test_posix_requires_matching_ctime_even_for_a_windows_executable(self):
        path = input_stat()
        self.assertEqual(self.add([path] * 3, [path] * 2, host="posix", name="play_test.exe"), sha(b"input"))
        with self.assertRaisesRegex(ValueError, "Changed input"):
            self.add([path] * 3, [input_stat(st_ctime_ns=5)] * 2, host="posix", name="play_test.exe")

    def test_windows_rejects_a_different_file_at_open(self):
        path = input_stat(st_birthtime_ns=6)
        for field, value in (("st_dev", 7), ("st_ino", 7), ("st_nlink", 2), ("st_mode", stat.S_IFDIR),
                             ("st_size", 7), ("st_mtime_ns", 7), ("st_birthtime_ns", 7),
                             ("st_file_attributes", stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            opened = input_stat(**{**vars(path), "st_ctime_ns": 5, field: value})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "Changed input"):
                self.add([path] * 3, [opened] * 2)

    def test_windows_requires_stability_within_each_source(self):
        path = input_stat(st_birthtime_ns=6)
        opened = input_stat(st_ctime_ns=5, st_birthtime_ns=6)
        for field in ("st_ctime_ns", "st_ino", "st_nlink", "st_size", "st_mtime_ns", "st_birthtime_ns"):
            # A new ctime equal to the other source's value is still a change.
            changed_path = input_stat(**{**vars(path), field: 5 if field == "st_ctime_ns" else 7})
            changed_fd = input_stat(**{**vars(opened), field: 4 if field == "st_ctime_ns" else 7})
            with self.subTest(field=field, when="before open"), self.assertRaisesRegex(ValueError, "Changed input"):
                self.add([path, changed_path], [])
            with self.subTest(field=field, when="path after read"), self.assertRaisesRegex(ValueError, "Changed input"):
                self.add([path, path, changed_path], [opened] * 2, name=pack.LICENSE)
            with self.subTest(field=field, when="fd after read"), self.assertRaisesRegex(ValueError, "Changed input"):
                self.add([path] * 3, [opened, changed_fd], name=pack.NOTICES)

    def test_recheck_rejects_link_or_reparse_point_after_read(self):
        path = input_stat()
        reparse = input_stat(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        for swapped in (input_stat(st_mode=stat.S_IFLNK), reparse):
            with self.subTest(swapped=swapped), self.assertRaisesRegex(ValueError, "Unexpected link"):
                self.add([path, path, swapped], [path] * 2)


class PreparePrebuiltTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "Revisão local"
        self.root.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))
        self.enterContext(mock.patch.object(sys, "prefix", str(self.root / "temporary venv")))
        self.host = self.enterContext(mock.patch.object(prebuilt, "host_target"))
        for operation in ("urllib.request.urlopen", "subprocess.Popen"):
            guard = self.enterContext(mock.patch(operation, side_effect=AssertionError(operation)))
            self.addCleanup(guard.assert_not_called)
        self.license = self.root / "LICENSE"
        self.notices = self.root / "THIRD-PARTY-NOTICES.txt"
        self.license.write_bytes(b"Fixture license\n")
        self.notices.write_bytes("Fixture notices ©\n".encode())

    def inputs(self, target="windows-x64"):
        self.host.return_value = target
        header = {"windows-x64": PE, "macos-arm64": ARM, "macos-x64": INTEL, "linux-x64": ELF}[target]
        release = prebuilt.Manifest(prebuilt.__version__, target, "", None)
        source = Path(tempfile.mkdtemp(prefix="Cópias ", dir=self.root))
        for name in reversed(release.names):
            path = source / name
            path.write_bytes(header + name.encode())
            path.chmod(0o700)
        return dict(version=release.version, target=target, source=source, license_file=self.license,
                    notices=self.notices, output=self.root / ("Nova saída " + source.name))

    def test_every_target_round_trips_through_selected_and_install(self):
        pins = prebuilt.RELEASES.copy()
        for target in ("windows-x64", "macos-arm64", "macos-x64", "linux-x64"):
            with self.subTest(target=target):
                args = self.inputs(target)
                source, output = args["source"], args["output"]
                (source / "unrelated.exe").write_bytes(b"excluded")
                (source / "NOTICE.txt").write_bytes(b"unreviewed")
                (source / "nested").mkdir()
                (source / "nested" / "local.log").write_bytes(b"excluded")
                pin = pack.prepare(**args)
                self.assertEqual(prebuilt.RELEASES, pins)
                self.assertNotIn(prebuilt.PIN_ENV, os.environ)
                manifest = output / "manifest.json"
                archive = output / f"StudioWorkflow-{target}.zip"
                self.assertEqual({p.name for p in output.iterdir()}, {archive.name, "manifest.json", "manifest.sha256"})
                self.assertEqual(pin, sha(manifest.read_bytes()))
                self.assertEqual((output / "manifest.sha256").read_bytes(), f"{pin}  manifest.json\n".encode())
                self.assertNotIn(str(self.root), json.dumps(json.loads(manifest.read_bytes()), ensure_ascii=False))
                with mock.patch.dict(os.environ, {prebuilt.MANIFEST_ENV: str(manifest), prebuilt.PIN_ENV: pin}):
                    release = prebuilt.selected(target)
                    self.assertEqual(release.sha256, sha(archive.read_bytes()))
                    self.assertEqual(release.files, {name: sha((source / name).read_bytes()) for name in release.names})
                    with zipfile.ZipFile(archive) as bundle:
                        self.assertEqual(bundle.namelist(), [*release.names, self.license.name, self.notices.name])
                        self.assertEqual(bundle.comment, b"")
                        self.assertEqual(bundle.read(self.license.name), self.license.read_bytes())
                        self.assertEqual(bundle.read(self.notices.name), self.notices.read_bytes())
                        for info in bundle.infolist():
                            mode = 0o755 if info.filename in release.names else 0o644
                            self.assertEqual(info.external_attr >> 16, stat.S_IFREG | mode)
                            self.assertEqual(info.create_system, 3)
                            self.assertEqual(info.compress_type, zipfile.ZIP_DEFLATED)
                            self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))
                            self.assertEqual((info.extra, info.comment), (b"", b""))
                    folder = prebuilt.install(release, archive)
                    self.assertEqual({p.name for p in folder.iterdir()}, set(release.names))
                    for name in release.names:
                        self.assertEqual(prebuilt.installed(name).read_bytes(), (source / name).read_bytes())
                        if os.name != "nt" and target != "windows-x64":
                            self.assertEqual(stat.S_IMODE((folder / name).stat().st_mode), 0o755)

    def test_the_core_enters_the_package_only_when_supplied_with_its_exact_name(self):
        for target, name in (("windows-x64", "sw_core.exe"), ("macos-arm64", "sw_core")):
            with self.subTest(target=target):
                args = self.inputs(target)
                core = args["source"] / name
                core.write_bytes({"windows-x64": PE, "macos-arm64": ARM}[target] + b"core")
                core.chmod(0o700)
                pin = pack.prepare(**args)
                manifest = args["output"] / "manifest.json"
                with mock.patch.dict(os.environ, {prebuilt.MANIFEST_ENV: str(manifest), prebuilt.PIN_ENV: pin}):
                    release = prebuilt.selected(target)
                    self.assertEqual(release.names, (*prebuilt.tool_names(target), name))
                    self.assertEqual(release.files[name], sha(core.read_bytes()))
                    folder = prebuilt.install(release, args["output"] / release.asset)
                    self.assertEqual((folder / name).read_bytes(), core.read_bytes())
        args = self.inputs()
        (args["source"] / "SW_CORE.EXE").write_bytes(PE)
        with self.assertRaisesRegex(ValueError, "with or without sw_core.exe"):
            pack.prepare(**args)
        self.assertFalse(args["output"].exists())

    def test_candidate_manifest_selects_new_play_beside_same_version_windows_pin(self):
        old, new = self.inputs(), self.inputs()
        name = "play_test.exe"
        (new["source"] / name).write_bytes(PE + b"new build")
        pack.prepare(**old)
        pin = pack.prepare(**new)
        asset = "StudioWorkflow-windows-x64.zip"
        archive = old["output"] / asset
        published = prebuilt.Manifest(old["version"], old["target"], sha(archive.read_bytes()), None)
        self.enterContext(mock.patch.dict(prebuilt.RELEASES, {(published.version, published.target): published}))
        previous = prebuilt.install(published, archive) / name
        self.enterContext(mock.patch.object(binaries, "file_name", return_value=name))
        self.enterContext(mock.patch.object(binaries, "built", side_effect=AssertionError("unexpected build lookup")))
        search = mock.Mock(side_effect=AssertionError("unexpected PATH lookup"))

        def selected_play():
            return binaries.cargo_binary("play_test", self.root, search=search)

        self.assertEqual(selected_play(), previous)
        with mock.patch.dict(os.environ, {prebuilt.MANIFEST_ENV: str(new["output"] / "manifest.json"),
                                         prebuilt.PIN_ENV: pin}):
            candidate = prebuilt.selected(new["target"])
            with self.assertRaisesRegex(RuntimeError, "have not been installed"):
                selected_play()
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                prebuilt.install(candidate, archive)
            current = prebuilt.install(candidate, new["output"] / asset) / name
            self.assertNotEqual(current, previous)
            self.assertEqual(selected_play(), current)
            self.assertEqual(current.read_bytes(), (new["source"] / name).read_bytes())
            current.write_bytes(previous.read_bytes())
            with self.assertRaisesRegex(RuntimeError, "Installed SHA-256 mismatch"):
                selected_play()
        self.assertEqual(selected_play(), previous)

    def test_different_source_paths_times_and_modes_produce_identical_bytes(self):
        first, second = self.inputs("macos-arm64"), self.inputs("macos-arm64")
        for path in second["source"].iterdir():
            os.utime(path, (1700000000, 1700000000))
            path.chmod(0o755)
        self.assertEqual(pack.prepare(**first), pack.prepare(**second))
        for path in first["output"].iterdir():
            self.assertEqual(path.read_bytes(), (second["output"] / path.name).read_bytes())

    def test_version_target_and_wrong_headers_fail_before_output(self):
        for key, value in (("version", "wrong"), ("target", "unsupported"), ("target", "macos-x64")):
            args = self.inputs("macos-arm64")
            args[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                pack.prepare(**args)
            self.assertFalse(args["output"].exists())
        args = self.inputs()
        (args["source"] / "rbx_query.exe").write_bytes(ARM)
        with self.assertRaisesRegex(ValueError, "windows-x64"):
            pack.prepare(**args)

    def test_exact_names_required_even_on_case_insensitive_volumes(self):
        for change in ("missing", "case", "directory", "nested"):
            args = self.inputs()
            path = args["source"] / "play_test.exe"
            path.unlink()
            if change == "case":
                path.with_name(path.name.upper()).write_bytes(PE)
            if change == "directory":
                path.mkdir()
            if change == "nested":
                (path.parent / "nested").mkdir()
                (path.parent / "nested" / path.name).write_bytes(PE)
            with self.subTest(change=change), self.assertRaises(ValueError):
                pack.prepare(**args)
            self.assertFalse(args["output"].exists())

    def test_links_reparse_points_and_missing_execute_permission(self):
        args = self.inputs("macos-arm64")
        original = Path.lstat
        for path, mode, flags, links in (
            (args["source"], stat.S_IFDIR, stat.FILE_ATTRIBUTE_REPARSE_POINT, 1),
            (args["source"] / "play_test", stat.S_IFLNK, 0, 1),
            (self.notices, stat.S_IFREG, 0, 2),
        ):
            fake = SimpleNamespace(st_mode=mode, st_file_attributes=flags, st_nlink=links)
            with self.subTest(path=path.name), mock.patch.object(
                    Path, "lstat", lambda p: fake if p == path else original(p)), self.assertRaises(ValueError):
                pack.prepare(**args)
        with mock.patch.object(os, "access", return_value=False), self.assertRaisesRegex(ValueError, "execute"):
            pack.prepare(**args)
        self.assertFalse(args["output"].exists())

    def test_unavailable_file_identity_fails_before_staging(self):
        args = self.inputs()
        original = Path.lstat
        missing_id = input_stat(st_ino=0)
        with mock.patch.object(Path, "lstat", lambda p: missing_id if p == self.license else original(p)):
            with self.assertRaisesRegex(ValueError, "file ID"):
                pack.prepare(**args)
        self.assertFalse(args["output"].exists())

    def test_only_reviewed_text_files_are_accepted(self):
        args = self.inputs()
        with self.assertRaisesRegex(ValueError, "reviewed"):
            pack.prepare(**{**args, "notices": args["source"] / "play_test.exe"})
        for data in (b"", b" \n", b"\xff", b"text\x00binary"):
            self.notices.write_bytes(data)
            args = self.inputs()
            with self.subTest(data=data), self.assertRaises(ValueError):
                pack.prepare(**args)
            self.assertFalse(list(args["output"].glob("*.zip")))

    def test_installer_limits_also_apply_to_packaging(self):
        for limit in ("MEMBER_LIMIT", "TOTAL_LIMIT", "LIMIT"):
            args = self.inputs()
            with self.subTest(limit=limit), mock.patch.object(prebuilt, limit, 1), self.assertRaises(ValueError):
                pack.prepare(**args)
            self.assertFalse(list(args["output"].glob("*.zip")))

    def test_existing_destination_is_never_reused(self):
        args = self.inputs()
        args["output"].mkdir()
        with self.assertRaises(FileExistsError):
            pack.prepare(**args)
        old = args["output"] / "manifest.json"
        old.write_bytes(b"someone else's work")
        with self.assertRaises(FileExistsError):
            pack.prepare(**args)
        self.assertEqual(old.read_bytes(), b"someone else's work")
        self.assertEqual(list(args["output"].iterdir()), [old])

    def test_relative_paths_are_rejected_before_reading_members(self):
        args = self.inputs()
        with mock.patch.object(pack, "add_member") as add, \
                mock.patch.object(Path, "mkdir", side_effect=AssertionError("unexpected output")):
            for key in ("source", "license_file", "notices", "output"):
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, "absolute local"):
                    pack.prepare(**{**args, key: Path(args[key].name)})
            add.assert_not_called()
        self.assertFalse(args["output"].exists())

    def test_input_replaced_after_header_inspection_is_rejected(self):
        args = self.inputs()
        original = pack.add_member

        def substitute(bundle, path, info, executable):
            path.write_bytes(b"replacement")
            return original(bundle, path, info, executable)

        with mock.patch.object(pack, "add_member", substitute), self.assertRaisesRegex(ValueError, "Changed input"):
            pack.prepare(**args)
        marker = args["output"] / "INCOMPLETE"
        self.assertEqual(list(args["output"].iterdir()), [marker])
        self.assertEqual(list(marker.iterdir()), [])

    def test_late_file_collision_does_not_publish_a_zip_or_replace_the_file(self):
        args = self.inputs()
        other = args["output"] / "manifest.sha256"
        original = prebuilt._file_hash

        def collide(path):
            other.write_bytes(b"already reserved")
            return original(path)

        with mock.patch.object(prebuilt, "_file_hash", collide), self.assertRaises(FileExistsError):
            pack.prepare(**args)
        self.assertEqual(other.read_bytes(), b"already reserved")
        self.assertTrue((args["output"] / "INCOMPLETE").is_dir())
        self.assertFalse(list(args["output"].glob("*.zip")))

    def test_final_zip_name_cannot_overwrite_a_competing_file(self):
        args = self.inputs()
        other = args["output"] / "StudioWorkflow-windows-x64.zip"
        original = prebuilt._file_hash

        def collide(path):
            other.write_bytes(b"reserved")
            return original(path)

        with mock.patch.object(prebuilt, "_file_hash", collide), self.assertRaises(FileExistsError):
            pack.prepare(**args)
        self.assertEqual(other.read_bytes(), b"reserved")
        self.assertTrue((args["output"] / "INCOMPLETE").is_dir())
        manifest = json.loads((args["output"] / "manifest.json").read_bytes())
        self.assertNotEqual(manifest["sha256"], sha(other.read_bytes()))

    def test_tampering_after_packaging_fails_independent_install_checks(self):
        args = self.inputs()
        pin = pack.prepare(**args)
        manifest = args["output"] / "manifest.json"
        os.environ.update({prebuilt.MANIFEST_ENV: str(manifest), prebuilt.PIN_ENV: pin})
        release = prebuilt.selected(args["target"])
        archive = args["output"] / release.asset
        archive.write_bytes(archive.read_bytes() + b"changed")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            prebuilt.install(release, archive)
        self.assertFalse(prebuilt.directory(release).exists())
        manifest.write_bytes(manifest.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "manifest SHA-256 mismatch"):
            prebuilt.selected(args["target"])

    def test_command_reports_only_the_target_and_digest_for_review(self):
        args = self.inputs()
        with mock.patch.object(sys, "stdout", io.StringIO()) as log:
            pack.main(["--target", args["target"], "--version", args["version"], "--source", str(args["source"]),
                       "--reviewed-license", str(self.license), "--reviewed-notices", str(self.notices),
                       "--output", str(args["output"])])
        self.assertIn(sha((args["output"] / "manifest.json").read_bytes()), log.getvalue())
        self.assertNotIn(str(self.root), log.getvalue())
