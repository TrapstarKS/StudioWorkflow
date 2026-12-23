"""The fonts and the sky of Studio on Linux: asked for, checked and extracted. The servers and the files here are synthetic."""

import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

from studioworkflow import __main__ as cli, linux, mcp, play_assets, playtest, studio_fonts

VERSION = "version-0123456789abcdef"
FONTS = {"One-Regular.ttf": b"one" * 500, "families\\One.json": b'{"faces":[]}', "families\\Two.json": b"{}"}
SKY = {"sky\\sky512_up.tex": b"up" * 90, "spawn.tex": b"spawn"}
SUN = {"sun.jpg": b"sun" * 40, "moon.jpg": b"moon" * 30}
IMAGES = {"face.png": b"face" * 20, "ui\\Scroll\\scroll-top.png": b"top"}


def archive(files, folders=("\\", "families\\"), links=()):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name, content in [*((folder, b"") for folder in folders), *files.items()]:
            item = zipfile.ZipInfo("x")
            item.filename = item.orig_filename = name  # As the ZIP of Roblox has it, with backslashes.
            item.compress_type = zipfile.ZIP_DEFLATED
            item.external_attr = (0o120777 if name in links else 0) << 16
            bundle.writestr(item, content)
    return data.getvalue()


class Answer(io.BytesIO):
    def __init__(self, data, url):
        super().__init__(data)
        self.url = url

    def geturl(self):
        return self.url


class StudioFontsTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.home)}))
        os.environ.pop("KIUSTUDIO_STUDIO_DIR", None)
        self.enterContext(mock.patch.object(studio_fonts.sys, "platform", "linux"))
        self.enterContext(mock.patch.object(studio_fonts.urllib.request, "urlopen", self.open))
        self.asked, self.redirect = [], None
        self.serve(archive(FONTS))

    def serve(self, package, *, size=None, digest=None, unpacked=None):
        def row(name, data, size=None, digest=None, unpacked=None):
            if unpacked is None:
                with zipfile.ZipFile(io.BytesIO(data)) as bundle:
                    unpacked = sum(item.file_size for item in bundle.infolist())
            return [name, digest or hashlib.md5(data).hexdigest(), str(size or len(data)), str(unpacked)]
        sky, sun, images = archive(SKY, folders=("sky\\",)), archive(SUN, folders=()), archive(IMAGES, folders=("ui\\",))
        rows = ["v0", *row("content-textures3.zip", sky), *row("content-sky.zip", sun), "Other.zip", "0" * 32, "1", "2",
                *row("content-textures2.zip", images), *row("content-fonts.zip", package, size, digest, unpacked)]
        self.pages = {studio_fonts.CURRENT: json.dumps({"clientVersionUpload": VERSION}).encode(),
                      f"{studio_fonts.FILES}/{VERSION}-rbxPkgManifest.txt": "\r\n".join(rows).encode(),
                      f"{studio_fonts.FILES}/{VERSION}-content-textures3.zip": sky,
                      f"{studio_fonts.FILES}/{VERSION}-content-sky.zip": sun,
                      f"{studio_fonts.FILES}/{VERSION}-content-textures2.zip": images,
                      f"{studio_fonts.FILES}/{VERSION}-content-fonts.zip": package}

    def open(self, url, timeout):
        self.asked.append(url)
        return Answer(self.pages[url], self.redirect or url)

    def nothing_installed(self):
        self.assertIsNone(linux.studio_fonts())
        self.assertFalse((self.home / "studioworkflow").is_dir() and os.listdir(self.home / "studioworkflow"))

    def test_without_confirm_it_says_the_size_and_the_folder_and_downloads_no_file(self):
        plan = studio_fonts.fetch()
        packages = {url: data for url, data in self.pages.items() if url.endswith(".zip")}
        self.assertEqual((plan["state"], plan["download_bytes"], plan["unpacked_bytes"], plan["destination"]),
                         ("dry_run", sum(map(len, packages.values())),
                          sum(len(data) for files in (FONTS, SKY, SUN, IMAGES) for data in files.values()),
                          str(linux.studio_directory())))
        self.assertEqual(set(plan["sources"]), set(packages))
        self.assertIn("belong to Roblox", plan["note"])
        self.assertFalse(any(url.endswith(".zip") for url in self.asked))
        self.assertFalse(list(self.home.iterdir()))

    def test_the_files_arrive_where_play_looks_for_them(self):
        self.assertEqual(linux.text_problem(), linux.NO_FONTS)
        done = studio_fonts.fetch(confirm=True)
        self.assertEqual((done["state"], done["installed"], done["files"]), ("installed", True, 9))
        self.assertTrue(studio_fonts.fetch()["installed"])
        folder = linux.studio_directory()
        found = {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}
        self.assertEqual(found, {f"{place}/{name}".replace("\\", "/"): data
                                 for place, files in (("content/fonts", FONTS), ("PlatformContent/pc/textures", SKY),
                                                       ("content/sky", SUN), ("content/textures", IMAGES))
                                 for name, data in files.items()})
        self.assertEqual(os.listdir(folder.parent), ["studio"])
        self.assertIsNone(linux.text_problem())
        with mock.patch.object(playtest.sys, "platform", "linux"):
            self.assertEqual(playtest.studio_folder(), folder)
            self.assertEqual(playtest._environment(str(self.home), False)["KIUSTUDIO_STUDIO_DIR"], str(folder))
            with mock.patch.dict(os.environ, {"KIUSTUDIO_STUDIO_DIR": "/own"}):
                self.assertEqual(playtest._environment(str(self.home), False)["KIUSTUDIO_STUDIO_DIR"], "/own")

    def test_a_second_download_replaces_the_first_and_a_failed_one_keeps_it(self):
        studio_fonts.fetch(confirm=True)
        self.serve(archive({"families\\New.json": b"new"}))
        studio_fonts.fetch(confirm=True)
        fonts = linux.studio_directory() / "content/fonts"
        self.assertEqual([path.name for path in fonts.rglob("*.*")], ["New.json"])
        self.serve(archive(FONTS), digest="0" * 32)
        with self.assertRaisesRegex(ValueError, "does not match the sum"):
            studio_fonts.fetch(confirm=True)
        self.serve(archive(FONTS))
        rename = Path.rename

        def refuse(path, target):
            if path.name == "new":
                raise PermissionError("no")
            return rename(path, target)
        with mock.patch.object(Path, "rename", refuse), self.assertRaises(PermissionError):
            studio_fonts.fetch(confirm=True)
        self.assertEqual([path.name for path in fonts.rglob("*.*")], ["New.json"])
        self.assertEqual(os.listdir(linux.data_directory()), ["studio"])

    def test_a_sky_that_differs_from_the_list_leaves_no_fonts_either(self):
        for name in ("content-textures3.zip", "content-sky.zip", "content-textures2.zip"):
            self.serve(archive(FONTS))
            address = f"{studio_fonts.FILES}/{VERSION}-{name}"
            self.pages[address] = self.pages[address][:-1] + b"x"
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, f"{name} does not match the sum"):
                studio_fonts.fetch(confirm=True)
            self.nothing_installed()

    def test_an_earlier_copy_without_the_sky_or_the_face_does_not_count_as_installed(self):
        fonts = linux.studio_directory() / "content/fonts/families"
        fonts.mkdir(parents=True)
        self.assertFalse(studio_fonts.fetch()["installed"])
        studio_fonts.fetch(confirm=True)
        self.assertTrue(studio_fonts.fetch()["installed"])
        (linux.studio_directory() / "content/textures/face.png").unlink()
        self.assertFalse(studio_fonts.fetch()["installed"])

    def test_no_file_leaves_the_destination(self):
        for name in ("..\\out.ttf", "families\\..\\..\\..\\out.ttf", "/etc/out.ttf", "\\out.ttf", "C:\\out.ttf",
                     "families\\\\out.ttf", ".\\out.ttf", "a\nb.ttf"):
            with self.subTest(name=name):
                self.serve(archive({**FONTS, name: b"x"}))
                with self.assertRaisesRegex(ValueError, "Unsafe file"):
                    studio_fonts.fetch(confirm=True)
                self.nothing_installed()
        self.assertFalse(list(self.home.rglob("out.ttf")))

    def test_a_link_or_a_repeated_name_is_refused(self):
        self.serve(archive({**FONTS, "link.ttf": b"/etc/passwd"}, links=("link.ttf",)))
        with self.assertRaisesRegex(ValueError, "Unsafe file"):
            studio_fonts.fetch(confirm=True)
        self.serve(archive({**FONTS, "families/One.json": b"again"}))
        with self.assertRaises(FileExistsError):
            studio_fonts.fetch(confirm=True)
        self.nothing_installed()

    def test_what_differs_from_the_list_of_roblox_is_refused(self):
        package = archive(FONTS)
        for changes, message in (({"digest": "0" * 32}, "does not match the sum"), ({"size": len(package) - 1}, "larger"),
                                 ({"size": len(package) + 1}, "does not match the sum"),
                                 ({"unpacked": 5}, "contents Roblox lists")):
            with self.subTest(changes=changes):
                self.serve(package, **changes)
                with self.assertRaisesRegex(ValueError, message):
                    studio_fonts.fetch(confirm=True)
        self.serve(b"not a zip", unpacked=9)
        with self.assertRaisesRegex(ValueError, "cannot be read"):
            studio_fonts.fetch(confirm=True)
        self.nothing_installed()

    def test_an_unexpected_answer_downloads_nothing(self):
        manifest = f"{studio_fonts.FILES}/{VERSION}-rbxPkgManifest.txt"
        good = dict(self.pages)
        for url, page in ((studio_fonts.CURRENT, b"<html>"), (studio_fonts.CURRENT, b"[]"),
                          (studio_fonts.CURRENT, b'{"clientVersionUpload":"../../x"}'),
                          (studio_fonts.CURRENT, b'{"clientVersionUpload":7}'), (manifest, b"v0\r\nOther.zip\r\n"),
                          (manifest, good[manifest].replace(b"v0", b"v1")), (manifest, b"v0\r\ncontent-fonts.zip"),
                          (manifest, good[manifest].replace(b"content-textures3", b"content-textures4")),
                          (manifest, good[manifest][:-1] + b"x")):
            with self.subTest(page=page[:40]):
                self.pages, self.asked = {**good, url: page}, []
                with self.assertRaisesRegex(ValueError, "expected format"):
                    studio_fonts.fetch(confirm=True)
                self.assertFalse(any(asked.endswith(".zip") for asked in self.asked))
        self.pages, self.redirect = good, "http://example.test/"
        with self.assertRaises(ValueError):
            studio_fonts.fetch(confirm=True)
        self.nothing_installed()

    def test_a_slow_download_ends(self):
        with mock.patch.object(studio_fonts.time, "monotonic", side_effect=[0, 1, 1, 2, 2, 301]), \
                self.assertRaisesRegex(TimeoutError, "Nothing was installed"):
            studio_fonts.fetch(confirm=True)
        self.nothing_installed()

    def test_the_command_downloads_only_with_confirm(self):
        for arguments, confirm in ((["studio-fonts"], False), (["studio-fonts", "--confirm"], True)):
            with mock.patch.object(studio_fonts, "fetch", return_value={"ok": True}) as fetch:
                cli.execute(cli.parser().parse_args(arguments))
            fetch.assert_called_once_with(confirm=confirm)

    def test_a_system_with_studio_does_not_need_it(self):
        with mock.patch.object(studio_fonts.sys, "platform", "win32"), self.assertRaisesRegex(ValueError, "for Linux"):
            studio_fonts.fetch(confirm=True)
        self.assertFalse(self.asked)


class TextlessPictureTest(unittest.TestCase):
    ROW = {"kind": "font", "asked": "rbxasset://fonts/families/LegacyArial.json 400", "screen": "Players.P.PlayerGui.Hud",
           "where": "Players.P.PlayerGui.Hud.Title", "reason": "no such font family"}

    def report(self, row):
        shot = {"complete": True, "missing_ui": [dict(row)]}
        report = {"steps_ok": True, "visual": {"captures": [shot], "first_frame_complete": True}}
        play_assets.capture_details(report, report["visual"], {})
        return report, shot

    def test_a_picture_without_its_text_is_not_complete(self):
        report, shot = self.report(self.ROW)
        self.assertEqual((shot["complete"], report["visual"]["first_frame_complete"], report["visual"]["render_incomplete"]),
                         (False, False, True))
        self.assertIn("Interface text is missing", report["asset_note"])

    def test_a_replaced_font_or_another_kind_stays_a_note(self):
        for row in ({**self.ROW, "drawn": "SourceSansPro-Regular"}, {**self.ROW, "kind": "video", "reason": "videos are not played"}):
            report, shot = self.report(row)
            self.assertTrue(shot["complete"] and report["visual"]["first_frame_complete"])
            self.assertNotIn("render_incomplete", report["visual"])
            self.assertNotIn("asset_note", report)

    def test_the_hint_names_the_command_on_linux_and_not_the_wait_for_assets(self):
        for system, problem, hint in (("linux", linux.NO_FONTS, linux.NO_FONTS), ("linux", None, mcp.TEXT_HINT),
                                      ("win32", linux.NO_FONTS, mcp.TEXT_HINT)):
            report, _ = self.report(self.ROW)
            report.update(ok=False, render_incomplete=True)
            with self.subTest(system=system, problem=problem), mock.patch.object(mcp.sys, "platform", system), \
                    mock.patch.object(linux, "text_problem", return_value=problem):
                mcp.play_hints(report)
            self.assertEqual(report["hints"], [hint, mcp.PICTURE_ONLY_HINT])

    def test_the_hint_names_the_command_for_a_missing_default_sky(self):
        for system, problem, named in (("linux", linux.NO_FONTS, True), ("linux", None, False),
                                       ("win32", linux.NO_FONTS, False)):
            report = {"steps_ok": True, "render_incomplete": True,
                      "visual": {"captures": [{"complete": False, "sky_missing": True}], "first_frame_complete": False}}
            with self.subTest(system=system, problem=problem), mock.patch.object(mcp.sys, "platform", system), \
                    mock.patch.object(linux, "text_problem", return_value=problem):
                mcp.play_hints(report)
            self.assertEqual(report["hints"] == [linux.NO_FONTS, mcp.PICTURE_ONLY_HINT], named)
            self.assertEqual(linux.NO_FONTS in report["hints"], named)


if __name__ == "__main__":
    unittest.main()
