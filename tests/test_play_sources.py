"""Which copy of the place a Play uses when Roblox does not answer, and pictures of the live place."""

import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError

from studioworkflow import __main__ as cli, mcp, packages, playtest, studio
from studioworkflow.play_copy import PlaceCopy


def unreachable(*_):
    raise packages.CloudError()


class SourceCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.root / ".studio-workflow"
        self.folder = self.state / "play"
        self.folder.mkdir(parents=True)
        self.game = SimpleNamespace(root=self.root, state=self.state, config={"places": {"demo": {"place_id": 5}}},
                                    place=lambda name=None: "demo", cli=mock.Mock(side_effect=unreachable),
                                    live=mock.Mock(side_effect=mcp.NotLive("state: studio-open")))
        self.requests = []
        for name in ("PLAYS", "SAVED_OURS", "SAVED_HELD", "SAVED_DOWNLOADS"):
            self.enterContext(mock.patch.dict(getattr(mcp, name), clear=True))
        self.enterContext(mock.patch.object(mcp, "SAVED_RETRY_SECONDS", 0))
        self.enterContext(mock.patch.object(packages, "read_key", return_value="key"))
        self.download = self.enterContext(mock.patch.object(studio, "download_place"))
        self.enterContext(mock.patch.object(playtest, "play_test", side_effect=self.report))
        self.addCleanup(mcp.cancel_plays)

    def report(self, request, job=None):
        self.requests.append((request, job.saved_asset_place_id))
        self.one_use = job.one_use_place
        return {"ok": True, "place": Path(request["file"]).read_bytes().decode()}

    def play(self, **options):
        return mcp.tool_play_test(self.game, {"seconds": 1, "wait": 30, **options})

    def keep(self, version, *, folder=None, age=None):
        folder = folder or self.folder
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / f"demo-saved-v{version}.rbxl"
        file.write_text(f"v{version}")
        if age is not None:
            (self.folder / "demo-saved.json").write_text(json.dumps({"version": version, "saved_at": time.time() - age}))
        return file


class SilentRoblox(SourceCase):
    def test_the_newest_copy_here_is_played_and_the_report_says_it_was_not_confirmed(self):
        self.keep(9)
        self.keep(10, age=600)
        for status in (None, 500, 503):
            with self.subTest(status=status):
                self.game.cli.side_effect = packages.CloudError(status)
                result = self.play(source="saved")
                self.assertEqual(result["place"], "v10")
                source = result["place_source"]
                self.assertEqual((source["from"], source["version"]), ("saved", 10))
                self.assertAlmostEqual(source["saved_seconds_ago"], 600, delta=5)
                self.assertRegex(source["not_latest"], r"did not say which version is the newest .*v10, saved 60\d s ago")
        self.game.cli.assert_called_with("studio-saved", "--place", "demo", "--timeout", 5)
        self.download.assert_not_called()
        self.assertEqual(self.requests[0][1], 5, "the copy keeps the identity of its place")
        self.assertFalse(self.one_use)
        self.assertFalse(mcp.SAVED_HELD)

    def test_a_copy_older_than_a_version_known_here_is_not_played(self):
        self.keep(9)
        (self.state / "saved-demo.json").write_text(json.dumps(
            {"place_id": 5, "version": 10, "saved_at": time.time() - 60, "seen_at": time.time() - 30}))
        with self.assertRaisesRegex(mcp.ToolError, "v9, is older than version 10, which exists"):
            self.play(source="saved")
        self.assertFalse(self.requests)
        self.keep(10)
        self.assertEqual(self.play(source="saved")["place"], "v10")

    def test_the_warning_stays_with_local_scripts_and_in_a_verdict(self):
        self.keep(3)
        (self.root / "studio" / "demo" / "Files").mkdir(parents=True)
        result = self.play(source="saved", local_scripts=True, report="verdict")
        self.assertIn("of unknown age", result["place_source"]["not_latest"])
        self.assertIsNone(result["place_source"]["saved_seconds_ago"])

    def test_without_a_copy_the_error_and_the_usual_patience_stay(self):
        with self.assertRaisesRegex(mcp.ToolError, "Could not read the saved versions of the place: .*unreachable"):
            self.play(source="saved")
        self.game.cli.assert_called_once_with("studio-saved", "--place", "demo")
        self.assertFalse(self.requests)

    def test_an_answer_that_refuses_never_plays_an_older_copy(self):
        self.keep(4, age=1)
        for error in (packages.CloudError(401), packages.CloudError(403), packages.CloudError(404),
                      packages.CloudError(429), ValueError("bad reply"), RuntimeError("busy")):
            with self.subTest(error=str(error)):
                self.game.cli.side_effect = error
                with self.assertRaisesRegex(mcp.ToolError, "Could not read the saved versions"):
                    self.play(source="saved")
        self.assertFalse(self.requests)

    def test_a_picture_uses_the_copy_that_captures_keep(self):
        self.keep(6, age=60)
        kept = self.keep(7, folder=self.state / "captures" / "saved")
        os.utime(kept, (time.time() - 300,) * 2)
        source = self.play(source="saved", steps=[{"capture": True}])["place_source"]
        self.assertEqual(self.requests[0][0]["file"], str(kept))
        self.assertEqual(source["version"], 7)
        self.assertAlmostEqual(source["used_seconds_ago"], 300, delta=5)
        self.assertRegex(source["not_latest"], r"v7, last used 30\d s ago")
        self.assertFalse(mcp.SAVED_HELD)

    def test_the_copy_stays_while_it_plays_and_one_that_vanished_gives_way(self):
        kept = self.keep(9, age=7200)
        os.utime(kept, (time.time() - 2 * mcp.SAVED_GRACE_SECONDS,) * 2)
        during = []

        def play(request, job=None):
            os.utime(kept, (time.time() - 2 * mcp.SAVED_GRACE_SECONDS,) * 2)
            mcp.drop_older_saved(self.folder, "demo", 10)  # another run meanwhile got the version 10
            during.append(kept.is_file())
            return self.report(request, job)
        with mock.patch.object(playtest, "play_test", side_effect=play):
            for steps in ({}, {"steps": [{"capture": True}]}):
                self.assertEqual(self.play(source="saved", **steps)["place"], "v9")
        self.assertEqual(during, [True, True])
        self.assertFalse(mcp.SAVED_HELD)
        # Captures drop older copies from their own folder too.
        pictured = self.keep(12, folder=self.state / "captures" / "saved")

        def capture(request, job=None):
            os.utime(pictured, (time.time() - 2 * mcp.SAVED_GRACE_SECONDS,) * 2)
            mcp.drop_older_saved(pictured.parent, "demo", 13)
            during.append(pictured.is_file())
            return self.report(request, job)
        with mock.patch.object(playtest, "play_test", side_effect=capture):
            self.assertEqual(self.play(source="saved", steps=[{"capture": True}])["place"], "v12")
        self.assertEqual((during[2:], mcp.SAVED_HELD), ([True], {}))
        pictured.unlink()
        found = mcp.saved_copies

        def vanished(folders, key):
            return [(11, folder / f"{key}-saved-v11.rbxl") for folder in folders] + found(folders, key)
        with mock.patch.object(mcp, "saved_copies", vanished):
            for steps in ({}, {"steps": [{"capture": True}]}):
                self.assertEqual(self.play(source="saved", **steps)["place_source"]["version"], 9)
            kept.unlink()
            with self.assertRaisesRegex(mcp.ToolError, "Could not read the saved versions"):
                self.play(source="saved")

    def test_a_read_of_instances_still_hears_that_roblox_did_not_answer(self):
        self.keep(8, age=1)
        with self.assertRaisesRegex(mcp.ToolError, "unreachable"):
            mcp.saved_place(self.game, "demo")
        self.game.cli.assert_called_once_with("studio-saved", "--place", "demo")

    def test_the_query_takes_the_limit_it_is_given(self):
        config = self.root / "studio-workflow.json"
        config.write_text(json.dumps({"version": 1, "places": {"demo": {"place_id": 5}}}))
        opened = contextlib.nullcontext(SimpleNamespace(
            config={"package_api_key_file": "key", "places": {"demo": {"place_id": 5}}}, close=lambda: None))
        with mock.patch.object(cli, "Workspace", return_value=opened.enter_result), \
                mock.patch.object(packages, "urlopen", side_effect=URLError("timed out")) as opener, \
                mock.patch.object(packages.time, "sleep"):
            for options, limit in (((), 60), (("--timeout", "5"), 5)):
                with self.assertRaises(packages.CloudError):
                    cli.execute(cli.parser().parse_args(["--root", str(self.root), "studio-saved", "--place", "demo",
                                                         *options]))
                self.assertEqual(opener.call_args_list[0].kwargs["timeout"], limit)
                self.assertLess(opener.call_args.kwargs["timeout"], limit)
                opener.reset_mock()


class KnownVersion(SourceCase):
    def setUp(self):
        super().setUp()
        self.keep(10, age=60)
        self.game.cli = mock.Mock(return_value={"latest_version": 11, "saved_seconds_ago": 3, "safe_to_close": True})

    def refused(self, code, reason):
        """Closed at the end: one left open warns later, on the stderr of whatever test runs then."""
        error = HTTPError("u", code, reason, {}, io.BytesIO())
        self.addCleanup(error.close)
        return error

    def test_a_download_that_failed_once_is_tried_again(self):
        for error in (packages.CloudError(), packages.CloudError(502), URLError("reset"), TimeoutError(),
                      self.refused(503, "busy"), http.client.IncompleteRead(b"")):
            with self.subTest(error=repr(error)):
                self.download.reset_mock()
                self.download.side_effect = [error, b"<roblox!new"]
                result = self.play(source="saved")
                self.assertEqual(result["place"], "<roblox!new")
                self.assertNotIn("not_latest", result["place_source"])
                self.assertEqual(self.download.call_count, 2)
                (self.folder / "demo-saved-v11.rbxl").unlink()

    def test_the_older_copy_is_never_played_once_a_newer_version_is_known(self):
        for error, tries in ((packages.CloudError(), 2), (packages.CloudError(403), 1), (RuntimeError("not a place"), 1),
                             (self.refused(404, "gone"), 1)):
            with self.subTest(error=repr(error)):
                self.download.reset_mock()
                self.download.side_effect = error
                with self.assertRaisesRegex(mcp.ToolError, r"Could not download the saved place \(v11\)"):
                    self.play(source="saved")
                self.assertEqual(self.download.call_count, tries)
        self.assertFalse(self.requests)


class LivePictures(SourceCase):
    PICTURE = [{"capture": True}]

    def export(self, place, operation, path=None):
        self.assertEqual((place, operation), ("demo", "export"))
        Path(path).write_text("live")
        return {}

    def test_the_observer_exports_the_copy_that_is_pictured(self):
        self.game.live.side_effect = self.export
        result = self.play(source="live", steps=self.PICTURE, asset_auth="studio")
        self.assertEqual(result["place"], "live")
        (request, place_id), = self.requests
        self.assertEqual(Path(request["file"]).parent, self.folder)
        self.assertEqual(Path(request["capture_dir"]).parent, self.state / "captures")
        self.assertEqual(place_id, 5)
        self.assertEqual([file.name for file in self.folder.iterdir()], ["demo-last.rbxl"])
        self.game.live.assert_called_once()

    def test_every_export_becomes_the_one_file_that_a_warm_process_knows(self):
        self.game.live.side_effect = self.export
        for source in ("live", "live", "last"):
            self.assertEqual(self.play(source=source)["place"], "live")
            self.assertFalse(self.one_use)
        self.assertEqual({request["file"] for request, _ in self.requests}, {str(self.folder / "demo-last.rbxl")})
        self.assertEqual([file.name for file in self.folder.iterdir()], ["demo-last.rbxl"])

    def test_a_run_never_replaces_the_file_that_another_one_plays(self):
        self.game.live.side_effect = self.export
        kept = self.folder / "demo-last.rbxl"
        kept.write_text("older")
        other = PlaceCopy(kept)  # as in another server of this workspace
        other.settle(None)
        self.assertEqual(self.play(source="live")["place"], "live")
        self.assertNotEqual(self.requests[0][0]["file"], str(kept))
        self.assertTrue(self.one_use, "no process waits for a file that no later Play has")
        self.assertEqual((kept.read_text(), len(list(self.folder.iterdir()))), ("older", 1))
        other.close()
        self.play(source="live")
        self.assertEqual((self.requests[1][0]["file"], self.one_use, kept.read_text()), (str(kept), False, "live"))

    def exported(self, name, text, age):
        file = self.folder / name
        file.write_text(text)
        os.utime(file, (time.time() - age,) * 2)
        return PlaceCopy(self.folder / "demo-last.rbxl", file)

    def test_an_older_export_never_replaces_a_newer_one(self):
        kept = self.folder / "demo-last.rbxl"
        for overlap in (True, False):
            with self.subTest(overlap=overlap):
                older = self.exported("demo-1-1.rbxl", "older", 60)
                newer = self.exported("demo-1-2.rbxl", "newer", 30)
                jobs = [SimpleNamespace(request={"file": str(copy.exported)}, one_use_place=False)
                        for copy in (newer, older)]
                newer.settle(jobs[0])
                if not overlap:
                    newer.close()
                older.settle(jobs[1])
                newer.close()
                self.assertEqual(Path(jobs[1].request["file"]).read_text(), "older", "each run plays its own export")
                self.assertTrue(jobs[1].one_use_place)
                older.close()
                self.assertEqual([(file.name, file.read_text()) for file in self.folder.iterdir()],
                                 [(kept.name, "newer")])
                kept.unlink()

    def test_a_copy_from_the_future_does_not_stay_forever(self):
        self.exported("demo-last.rbxl", "wrong clock", -3600)
        copy = self.exported("demo-1-1.rbxl", "live", 0)
        copy.settle(SimpleNamespace(request={}))
        copy.close()
        self.assertEqual(copy.last.read_text(), "live")

    def test_the_age_of_the_last_export_is_of_the_file_that_was_played(self):
        self.exported("demo-last.rbxl", "older", 3600)
        found = mcp.play_place

        def replaced(*args, **options):
            place = found(*args, **options)
            copy = self.exported("demo-1-1.rbxl", "newer", 60)  # a live run that was already on its way
            copy.settle(SimpleNamespace(request={}))
            copy.close()
            return place
        with mock.patch.object(mcp, "play_place", replaced):
            result = self.play(source="last")
        self.assertEqual((result["place"], result["place_source"]["from"]), ("newer", "last"))
        self.assertAlmostEqual(result["place_source"]["exported_seconds_ago"], 60, delta=5)

    def test_a_cancelled_run_gives_the_file_back(self):
        kept = self.folder / "demo-last.rbxl"
        kept.write_text("older")
        for settled, text in ((False, "older"), (True, "new")):
            export = self.folder / "demo-1-1.rbxl"
            export.write_text("new")
            copy = PlaceCopy(kept, export)
            if settled:
                copy.settle(SimpleNamespace(request={}))
            copy.close(cancelled=True)
            self.assertEqual((kept.read_text(), export.exists(), copy.held), (text, False, None))

    def test_a_place_that_studio_has_is_refused_before_any_picture(self):
        with self.assertRaisesRegex(mcp.ToolError, 'no observer is live.*source="saved"'):
            self.play(source="live", steps=self.PICTURE)
        for source in ({}, {"source": "last"}):
            with self.subTest(source=source), self.assertRaisesRegex(mcp.ToolError, 'source="live"'):
                self.play(steps=self.PICTURE, **source)
        self.assertFalse(self.requests)
        self.assertFalse((self.state / "captures").exists())

    def test_live_pictures_keep_the_limits_of_a_picture(self):
        for options in ({"allow_http": True}, {"profile": "save"}, {"players": 2}):
            with self.subTest(options=options), self.assertRaises(mcp.ToolError):
                self.play(source="live", steps=self.PICTURE, **options)
        self.game.live.assert_not_called()

    def test_the_command_line_plays_the_live_place_and_seeds_only_a_saved_one(self):
        self.game.live.side_effect = self.export
        with mock.patch.object(mcp, "Game", return_value=self.game), \
                mock.patch.object(cli.sys, "stdout", io.StringIO()) as output:
            self.assertEqual(cli.main(["--root", str(self.root), "play-test", "--source", "live", "--place", "demo",
                                       "--steps", json.dumps(self.PICTURE)]), 0)
        self.assertEqual(json.loads(output.getvalue())["place"], "live")
        with mock.patch.object(cli.sys, "stderr", io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["seed-assets", "--source", "live", "--asset-auth", "studio"])


if __name__ == "__main__":
    unittest.main()
