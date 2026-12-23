"""tests/mac_job.py with small commands in place of its real stages."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError
import zipfile
import zlib

import mac_check
import mac_job
from mac_job import Stage
from studioworkflow import playtest, studio_fonts

ROOT = Path(__file__).resolve().parents[1]


def python(code):
    return [sys.executable, "-c", code]


class JobTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(mac_job, "OUTPUT", self.folder / "out"))
        self.enterContext(mock.patch.object(mac_job, "facts", return_value={"macOS": "26.7"}))
        self.github = self.folder / "github.md"
        self.enterContext(mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(self.github), "GITHUB_ACTIONS": ""}))

    def job(self, *stages, arguments=()):
        output = io.StringIO()
        with mock.patch.object(mac_job, "stages", return_value=stages), contextlib.redirect_stdout(output):
            code = mac_job.main(arguments)
        return code, output.getvalue(), self.github.read_text(encoding="utf-8")

    def test_every_stage_runs_and_the_summary_tells_all_of_them(self):
        after = self.folder / "after"
        code, output, summary = self.job(
            Stage("first", "suite", [python("print('the reason'); raise SystemExit(3)"), python("print('never')")], 60,
                  after=[python(f"open({str(after)!r}, 'w').close()")]),
            Stage("missing", "rust", [["no-such-program-here"]], 60),
            Stage("left out", "play", [], 60, skip="no package | yet"),
            Stage("last", "check", [python("import os; print(os.environ['SPECIAL'])")], 60, env={"SPECIAL": "seen"}))
        self.assertEqual(code, 1)
        self.assertTrue(after.exists())
        self.assertEqual(re.findall(r"^\| (\S+) \| ([^|]+) \|", summary, re.M)[1:],
                         [("❌", "first"), ("❌", "missing"), ("⚪", "left out"), ("✅", "last")])
        self.assertIn("exit code 3", summary)
        self.assertIn("the reason", summary)
        self.assertIn("no package \\| yet", summary)
        self.assertIn("seen", summary)
        self.assertNotIn("never\n", summary)
        self.assertIn("===== first:", output)  # the end of the plain log tells the failures again
        self.assertIn("[     ok] last: passed", output)

    def test_a_failure_shows_the_logs_of_the_bridge_before_they_are_removed(self):
        logs = self.folder / "state"
        logs.mkdir()
        (logs / "supervisor.log").write_text("port in use\n", encoding="utf-8")
        remove = python(f"import shutil; shutil.rmtree({str(logs)!r})")
        for code, shown in ((0, False), (3, True)):
            summary = self.job(Stage("install", "install", [python(f"raise SystemExit({code})")], 60, logs=logs,
                                     after=[remove] if code else None))[2]
            with self.subTest(code=code):
                self.assertIs("--- supervisor.log\nport in use" in summary, shown)
        self.assertFalse(logs.exists())

    def test_a_stage_that_hangs_is_ended_and_the_next_one_runs(self):
        begun = time.monotonic()
        code, _, summary = self.job(Stage("stuck", "suite", [python("import time; time.sleep(600)")], 1),
                                    Stage("last", "check", [python("pass")], 60))
        self.assertLess(time.monotonic() - begun, 300)
        self.assertEqual(code, 1)
        self.assertIn("no end after 1 s", summary)
        self.assertIn("| ✅ | last |", summary)

    def test_a_job_cut_short_leaves_what_it_knew(self):
        def cut(log, deadline):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.job(Stage("done", "suite", [python("pass")], 60), Stage("cut", "check", [cut], 60))
        summary = self.github.read_text(encoding="utf-8")
        self.assertIn("| ✅ | done |", summary)
        self.assertIn("| ⏳ | cut |", summary)

    def test_a_second_run_can_repeat_only_what_failed(self):
        chosen = [Stage(kind, kind, [python("pass")], 30) for kind in ("build", "check", "suite")]
        for arguments in (["--only", "build", "check"], ["--only", "build", "--only", "check"]):
            with self.subTest(arguments=arguments):
                code, _, summary = self.job(*chosen, arguments=arguments)
                self.assertEqual((code, re.findall(r"^\| \S+ \| (\w+) \| \d", summary, re.M)), (0, ["build", "check"]))

    def test_the_check_without_the_build_names_no_executable(self):
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("STUDIOWORKFLOW_CORE", None)
        code = "import os, sys; sys.exit('STUDIOWORKFLOW_CORE' in os.environ)"
        for only, expected in (["check"], 0), (["build", "check"], 1):
            stage = Stage("check", "check", [python(code)], 30, env={"STUDIOWORKFLOW_CORE": "tools/sw_core"})
            self.assertEqual(self.job(stage, arguments=["--only", *only])[0], expected)

    def test_a_stage_asked_for_by_name_has_to_run(self):
        stages = Stage("check", "check", [python("pass")], 30), Stage("play", "play", [], 30, skip="not published yet")
        self.assertEqual(self.job(*stages)[0], 0)
        code, _, summary = self.job(*stages, arguments=["--only", "play"])
        self.assertEqual(code, 1)
        self.assertRegex(summary, r"(?m)^\| ❌ \| play \| 0 \| not published yet \|$")

    def test_the_page_of_the_run_tells_the_failures_without_the_log(self):
        def announced(*stages):
            output = self.job(*stages)[1]
            self.assertLess(output.index("::remove-matcher owner=python::"), output.index("::group::"))
            found = re.findall(r"^::(notice|error) title=(.*?)::(.*)$", output, re.M)
            found = [(kind, title, message.replace("%0A", "\n").replace("%25", "%")) for kind, title, message in found]
            self.assertTrue(all(len(message) <= 4096 for _, _, message in found))
            return found

        long = python("print('start ' + 'x' * 9000); print('100% of a: b, c'); raise SystemExit(3)")
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            notice, *errors = announced(Stage("Suite, one: two", "suite", [long], 60),
                                        Stage("left out", "play", [], 60, skip="no package"))
            self.assertEqual(notice[:2], ("notice", "Every stage"))
            self.assertIn("macOS: 26.7\n[failed] Suite, one: two (", notice[2])
            self.assertIn("[skipped] left out (0 s) no package", notice[2])
            self.assertEqual({error[:2] for error in errors}, {("error", "Suite%2C one%3A two")})
            text = "".join(error[2] for error in errors)
            self.assertIn("exit code 3", errors[0][2].splitlines()[0])
            self.assertIn("start x", text)
            self.assertIn("100% of a: b, c", text)
            # Ten in all, and every failure keeps the end of its log.
            found = announced(*(Stage(f"s{number}", "suite", [long], 60) for number in range(4)))
            self.assertEqual([kind for kind, _, _ in found].count("error"), 8)
            for number in range(4):
                self.assertTrue(any(title == f"s{number}" and "100% of a" in message for _, title, message in found))
            self.assertEqual([kind for kind, _, _ in announced(Stage("fine", "suite", [python("pass")], 60))], ["notice"])
            # What a stage that passed counted or skipped shows too.
            told = "print('[     ok] Play (3 s)\\n[skipped] picture (0 s) no Metal\\nskipped 2: no git\\nRan 9 tests\\nnoise')"
            _, notice = announced(Stage("check", "check", [python(told)], 60))
            self.assertEqual(notice, ("notice", "check", "[     ok] Play (3 s)\n[skipped] picture (0 s) no Metal\n"
                                      "skipped 2: no git\nRan 9 tests"))
        self.assertNotIn("::error", self.job(Stage("bad", "suite", [python("raise SystemExit(3)")], 60))[1])

    def test_all_passed(self):
        self.assertEqual(self.job(Stage("only", "suite", [python("pass")], 60))[0], 0)


class FactsTest(unittest.TestCase):
    def test_a_fact_that_cannot_be_read_does_not_stop_the_job(self):
        with (mock.patch.object(mac_job.sys, "platform", "darwin"),
              mock.patch.object(mac_job.os, "getuid", return_value=501, create=True),
              mock.patch.object(mac_job.subprocess, "run", side_effect=OSError),
              mock.patch("studioworkflow.mac_windows.trusted", side_effect=AttributeError),
              mock.patch("studioworkflow.play_video.encoder_status", return_value={"status": "missing"})):
            found = mac_job.facts()
        self.assertEqual((found["Accessibility granted"], found["login session"], found["FFmpeg"]),
                         ("unknown (AttributeError)", "unknown (OSError)", "missing"))


class StagesTest(unittest.TestCase):
    def stages(self, found, session=True, **environment):
        with (mock.patch.object(mac_job, "published", return_value=found),
              mock.patch.object(mac_job, "login_session", return_value=session),
              mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true", **environment})):
            return list(mac_job.stages(["python3.14", "python3.11"], Path("scratch")))

    def test_an_unpublished_package_leaves_the_rest_of_setup(self):
        stages = self.stages((None, "not yet"))
        self.assertEqual({stage.kind for stage in stages},
                         {"install", "suite", "build", "check", "rust", "native", "play"})
        self.assertEqual([stage.kind for stage in stages if stage.skip], ["play"])
        self.assertEqual(stages[0].env, {"STUDIOWORKFLOW_SKIP_BINARIES": "1"})
        published = self.stages(("https://example.invalid/tools.zip", None))
        self.assertEqual((published[0].env, [stage for stage in published if stage.skip]), ({}, []))

    def test_every_kind_of_stage_can_be_chosen(self):
        self.assertEqual({stage.kind for stage in self.stages((None, "not yet"))}, set(mac_job.KINDS))

    def test_only_github_uses_the_plugin_folder_of_the_user(self):
        for github, inside in (("", True), ("true", False)):
            install = self.stages((None, "not yet"), GITHUB_ACTIONS=github)[0]
            with self.subTest(github=github):
                self.assertIs("--plugins-dir" in install.commands[1], inside)

    def test_without_a_login_session_setup_runs_and_no_bridge_is_expected(self):
        for session in (True, False):
            install = self.stages((None, "not yet"), session)[0]
            setups = [command for command in install.commands if not callable(command) and command[0] == "sh"]
            with self.subTest(session=session):
                self.assertEqual(["--startup" in command for command in setups], [session] * 2)
                self.assertEqual(sum(map(callable, install.commands)), 2 if session else 0)
                self.assertEqual("no login session" in install.name, not session)

    def test_a_mac_without_rust_skips_what_it_cannot_build_but_github_does_not(self):
        with mock.patch.object(mac_job.shutil, "which", return_value=None):
            for github, skipped in (("", {"build", "rust", "native"}), ("true", set())):
                stages = self.stages(("https://example.invalid/tools.zip", None), GITHUB_ACTIONS=github)
                with self.subTest(github=github):
                    self.assertEqual({stage.kind for stage in stages if stage.skip}, skipped)
                    # The check then looks for installed tools instead of files that nobody built.
                    check, = (stage for stage in stages if stage.kind == "check")
                    self.assertEqual(bool(check.env), not skipped)

    def test_the_check_refuses_a_named_executable_that_does_not_exist(self):
        with mock.patch.dict(os.environ, {"STUDIOWORKFLOW_RBX_QUERY": "no/such/file"}), \
                self.assertRaisesRegex(RuntimeError, "STUDIOWORKFLOW_RBX_QUERY names a file that does not exist"):
            mac_check.tool("rbx_query")

    def test_the_published_tools_are_checked_where_nothing_was_built(self):
        *_, play = self.stages(("https://example.invalid/tools.zip", None))
        self.assertEqual(play.kind, "play")
        (interpreter, script, *options), = play.commands
        self.assertEqual(script, Path("scratch/StudioWorkflow/tests/mac_check.py"))
        self.assertEqual(interpreter, Path("scratch/StudioWorkflow/.venv/bin/python"))
        self.assertEqual(options, ["--tools", "--output", mac_job.OUTPUT / "mac-check-published.json"])

    def test_a_tool_that_was_not_checked_fails_only_where_every_tool_is_needed(self):
        steps = {"signatures": [], "studio_files": "", "offline": [], "play": {}, "login_service": {}, "unit_tests": []}
        output = Path(self.enterContext(tempfile.TemporaryDirectory())) / "out/check.json"
        for skipped, options, code in (((), ["--tools"], 0), (("play",), [], 0), (("play",), ["--tools"], 1),
                                       (("offline",), ["--tools"], 1), (("login_service",), ["--tools"], 0)):
            with self.subTest(skipped=skipped, options=options), contextlib.ExitStack() as patches:
                for name, detail in steps.items():
                    patches.enter_context(mock.patch.object(mac_check, name, side_effect=mac_check.Skipped("not here")
                                                            if name in skipped else None, return_value=detail))
                patches.enter_context(mock.patch.object(mac_check, "host", return_value={}))
                patches.enter_context(contextlib.redirect_stdout(io.StringIO()))
                self.assertEqual(int(mac_check.main([*options, "--output", str(output)])), code)
                told = json.loads(output.read_text(encoding="utf-8"))
                self.assertIs(told["ok"], not code)
                # Nobody downloads anything by running the plain check.
                self.assertEqual("files of Studio for the picture" in [step["step"] for step in told["steps"]], bool(options))

    def test_without_studio_its_files_are_used_only_when_they_match_the_sum(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        packages = {}
        for package, name in (("content-fonts.zip", "families\\Arial.json"), ("content-textures3.zip", "sky\\up.tex"),
                              ("content-sky.zip", "sun.jpg"), ("content-textures2.zip", "face.png"), ("unsafe", "..\\..\\..\\..\\up.tex")):
            with zipfile.ZipFile(data := io.BytesIO(), "w") as bundle:
                bundle.writestr("\\families\\", "")  # as Roblox writes a folder
                bundle.writestr(name, "{}")
            packages[package] = data.getvalue()

        def listed(url, *_):
            if url == studio_fonts.CURRENT:
                return '{"clientVersionUpload": "version-1"}'
            return "\n".join(["v0", *(str(part) for package in mac_check.PICTURE_FILES for part in (
                package, sums.get(package) or hashlib.md5(packages[package]).hexdigest().upper(), len(packages[package]), 2))])

        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("KIUSTUDIO_STUDIO_DIR", None)
        self.enterContext(mock.patch.object(mac_check.sys, "platform", "darwin"))
        self.enterContext(mock.patch.object(mac_check, "Path", side_effect=lambda text: folder / text.strip("/"),
                                            home=lambda: folder))
        self.enterContext(mock.patch.object(studio_fonts, "_text", side_effect=listed))
        self.enterContext(mock.patch.object(studio_fonts, "_download", side_effect=lambda url, dest, *_: dest.write(
            packages[url.removeprefix(f"{studio_fonts.FILES}/version-1-")])))
        good = packages["content-textures3.zip"]
        for sums, second, wrong in (({"content-textures3.zip": "0" * 32}, good, "textures3.zip does not match the sum"),
                                    ({}, packages["unsafe"], "unsafe file")):
            packages["content-textures3.zip"] = second
            with self.subTest(wrong=wrong), self.assertRaisesRegex(RuntimeError, wrong):
                mac_check.studio_files(folder)
            self.assertNotIn("KIUSTUDIO_STUDIO_DIR", os.environ)
        self.assertEqual(list(folder.rglob("up.tex")), [])
        packages["content-textures3.zip"] = good
        self.assertEqual(mac_check.studio_files(folder), "4 files from Roblox")
        self.assertTrue((folder / "studio/content/sky/sun.jpg").is_file())  # without it the whole sky is left out
        self.assertTrue((folder / "studio/content/textures/face.png").is_file())  # of the default character
        self.assertTrue((folder / "studio/content/fonts/families/Arial.json").is_file())
        self.assertTrue((folder / "studio/PlatformContent/pc/textures/sky/up.tex").is_file())
        self.assertEqual(os.environ.pop("KIUSTUDIO_STUDIO_DIR"), str(folder / "studio"))
        (folder / "Applications/RobloxStudio.app").mkdir(parents=True)
        with mock.patch.object(studio_fonts, "_text", side_effect=AssertionError("Studio is installed")):
            self.assertEqual(mac_check.studio_files(folder), "of the installed Studio")

    def picture(self, path, *parts):
        """A PNG of 100 x 60 with a sky and the named parts of the sample place, one kind of filter after another."""
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        def color(x, y):
            for name, (left, right, top, bottom), shown in (("block", (34, 48, 20, 35), (190, 30, 20)),
                                                           ("ball", (54, 68, 19, 33), (20, 110, 210)),
                                                           ("floor", (0, 100, 36, 60), (120, 122, 125))):
                if name in parts and left <= x < right and top <= y < bottom:
                    return shown
            return 120 + x % 7, 190 + y % 5, 215

        rows, above = b"", bytes(400)
        for y in range(60):
            line, kind = b"".join(bytes((*color(x, y), 255)) for x in range(100)), y % 5
            coded = bytearray()
            for i, value in enumerate(line):
                left, corner = (line[i - 4], above[i - 4]) if i >= 4 else (0, 0)
                guess = left + above[i] - corner
                paeth = min((left, above[i], corner), key=lambda near: abs(guess - near))
                coded.append((value - (0, left, above[i], (left + above[i]) // 2, paeth)[kind]) & 255)
            rows, above = rows + bytes((kind,)) + coded, line
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 100, 60, 8, 6, 0, 0, 0))
                         + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
        return path

    def test_the_picture_of_the_play_has_to_show_the_place_and_stays_beside_the_report(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shot, log = self.picture(folder / "shot.png", "block", "ball", "floor"), folder / "log.txt"
        log.write_text("mac-check 42\n", encoding="utf-8")
        report = {"ok": True, "log": str(log), "visual": {"captures": [{"path": str(shot)}]}}
        check = SimpleNamespace(options=SimpleNamespace(output=folder / "new/check.json"),
                                workflow=mock.Mock(return_value=json.dumps(report)))
        with mock.patch.object(mac_check, "tool", return_value=Path("play_test")), \
                mock.patch.object(mac_check, "metal", return_value=False) as metal, \
                mock.patch.object(mac_check, "sample", return_value=folder):
            # A Mac with no graphics device still runs the scripts of a place.
            self.assertEqual(set(mac_check.play(check, folder, False)), {"seconds"})
            self.assertNotIn("capture", check.workflow.call_args.args[-1])
            with mock.patch.object(mac_check.sys, "platform", "darwin"), \
                    self.assertRaisesRegex(mac_check.Skipped, "no Metal device"):
                mac_check.play(check, folder)
            metal.return_value = True
            self.assertEqual(mac_check.play(check, folder)["picture"], [100, 60])
            asked = check.workflow.call_args
            self.assertIn("capture", asked.args[-1])
            # The Play tells why it stopped only when nobody cuts it first. A first picture on a virtual Mac is slow.
            limit = playtest.time_limit({"seconds": 20, "steps": json.loads(asked.args[-1])})
            self.assertGreaterEqual(asked.kwargs["timeout"], limit)
            self.assertEqual((folder / "new/check.png").read_bytes(), shot.read_bytes())
            for parts, lost in ((("ball", "floor"), "the red block"), (("block", "ball"), "the gray floor"),
                                ((), "the red block, the blue ball, the gray floor")):
                self.picture(shot, *parts)
                with self.assertRaisesRegex(RuntimeError, f"does not show {lost}$"):
                    mac_check.play(check, folder)
            self.assertEqual((folder / "new/check.png").read_bytes(), shot.read_bytes())  # the bad one is kept too
            self.picture(shot, "block")
            check.workflow.return_value = json.dumps({"log": "x" * 2000, **report, "ok": False, "asset_note": "no font"})
            with self.assertRaisesRegex(RuntimeError, "the Play failed: .*no font"):
                mac_check.play(check, folder)
            self.assertEqual((folder / "new/check.png").read_bytes(), shot.read_bytes())

    def test_the_check_tells_why_each_native_test_failed(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "tests").mkdir()
        (folder / "tests/broken.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            "    def test_a(self): self.assertEqual('launchd', 'systemd')\n"
            "    def test_b(self): open('no-such-file')\n    def test_c(self): pass\n", encoding="utf-8")
        (folder / "tests/unreadable.py").write_text("import no_such_module\n", encoding="utf-8")
        (folder / "tests/measured.py").write_text(
            "import sys, unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n"
            "    def test_b(self): print('FSEvents notice: 7 ms', file=sys.stderr)\n", encoding="utf-8")
        check = SimpleNamespace(left=lambda: 60)
        with mock.patch.object(mac_check, "ROOT", folder):
            measured, ran, ok = mac_check.unit_tests(check, "measured")
            self.assertEqual((measured, ran[:11], ok), ("FSEvents notice: 7 ms", "Ran 2 tests", "OK"))
            with self.assertRaises(RuntimeError) as caught:
                mac_check.unit_tests(check, "broken")
            for part in ("Ran 3 tests", "test_a (", "'launchd' != 'systemd'", "test_b (", "no-such-file"):
                self.assertIn(part, str(caught.exception))
            with self.assertRaisesRegex(RuntimeError, "no_such_module"):
                mac_check.unit_tests(check, "unreadable")

    def test_only_a_missing_file_means_that_the_package_is_not_published(self):
        from studioworkflow import __version__, prebuilt
        release = SimpleNamespace(url="https://example.invalid/tools.zip")
        for answer, found in ((HTTPError(release.url, 404, "", None, None), None), (URLError("offline"), release.url),
                              (HTTPError(release.url, 503, "", None, None), release.url)):
            with self.subTest(answer=answer), mock.patch.object(prebuilt, "host_target", return_value="macos-arm64"), \
                    mock.patch.dict(prebuilt.RELEASES, {(__version__, "macos-arm64"): release}), \
                    mock.patch.object(mac_job, "urlopen", side_effect=answer):
                self.assertEqual(mac_job.published()[0], found)

    def test_doctor_may_only_miss_studio(self):
        def answer(*wrong):
            checks = [{"name": name, "ok": name not in wrong} for name in ("git", "service", "studio")]
            return subprocess.CompletedProcess([], 1, json.dumps({"checks": checks}).encode(), b"")
        log = io.BytesIO()
        check = mac_job.healthy(["studioworkflow"])
        with mock.patch.object(mac_job.time, "sleep"), mock.patch.object(mac_job.subprocess, "run") as run:
            run.side_effect = [answer("service", "studio"), answer("studio")]
            self.assertIsNone(check(log, time.monotonic() + 600))
            run.side_effect = None
            run.return_value = answer("service", "studio")
            self.assertEqual(check(log, 0), "doctor: service, studio")
            run.return_value = subprocess.CompletedProcess([], 1, b"", b"broken")
            self.assertEqual(check(log, 0), "doctor: no answer")

    def test_the_workflow_runs_it_on_both_processors_and_nowhere_twice(self):
        workflow = (ROOT / ".github/workflows/test.yml").read_text(encoding="utf-8")
        mac = workflow[workflow.index("\n  mac:"):]
        # A manual run may name other machines. Every other run takes one of each processor.
        self.assertIn("      machines:\n", workflow[:workflow.index("\njobs:")])
        machines = re.search(r"os: \$\{\{ fromJSON\(inputs\.machines \|\| '(.*)'\) \}\}", mac)[1]
        self.assertEqual(json.loads(machines), ["macos-latest", "macos-26-intel"])
        self.assertIn("tests/mac_job.py --python python3.14 --python python3.11", mac)
        self.assertNotIn("macos-", workflow[workflow.index("\njobs:"):workflow.index("\n  mac:")])
        # The picture of the Play outlives the machine.
        self.assertIn("path: " + mac_job.OUTPUT.relative_to(ROOT).as_posix() + "\n", mac)


if __name__ == "__main__":
    unittest.main()
