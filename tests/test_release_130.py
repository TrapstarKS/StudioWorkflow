"""Offline release contracts. No executable, account, game or server is needed."""

from dataclasses import asdict
from fractions import Fraction
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tarfile
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

from studioworkflow import (__main__ as cli, __version__, code_identity, mcp, packages, play_inputs,
                            play_video, playtest, prebuilt)


ROOT = Path(__file__).resolve().parents[1]
SKILL_PAGES = ("assets", "edit", "instances", "performance", "play", "recovery", "save", "studio")
PACKAGE_DATA = ("observer.luau", "package_apply.luau", "studio_instances.luau", "skill/SKILL.md", "claude/setup.md",
                *(f"skill/pages/{name}.md" for name in SKILL_PAGES))
PACKAGE_SOURCES = (
    "studioworkflow/__init__.py", "studioworkflow/__main__.py",
    "studioworkflow/bridge.py", "studioworkflow/bridge_recovery.py",
    "studioworkflow/change.py", "studioworkflow/edit_owner.py", "studioworkflow/mac_process.py",
    "studioworkflow/mcp.py", "studioworkflow/mcp_health.py", "studioworkflow/observer_save.py",
    "studioworkflow/prebuilt.py", "studioworkflow/saved_content.py",
    "studioworkflow/studio.py", "studioworkflow/studio_lifecycle.py",
    *(f"studioworkflow/{name}" for name in PACKAGE_DATA),
)
SDIST_GUIDES = (
    "CHANGELOG.md", "CONTRIBUTING.md", "docs/setup.md", "docs/prebuilt.md", "docs/workflow.md",
    "docs/studio.md", "docs/mcp.md", "docs/play-test.md", "docs/api-diagnostics.md",
    "docs/visual-comparison.md", "docs/performance.md", "docs/measure-play.md", "docs/recording.md",
    "docs/release-1.3.0.md", "docs/release-1.4.0.md", "docs/release-1.5.0.md",
    "docs/release-1.6.0.md", "docs/release-1.6.1.md", "docs/release-1.7.0.md", "docs/release-1.7.1.md", "docs/release-1.7.2.md",
    "docs/release-1.8.0.md", "docs/release-1.8.1.md", "docs/release-1.8.2.md", "docs/release-1.8.3.md",
)
SDIST_SOURCES = (
    *PACKAGE_SOURCES, *SDIST_GUIDES, "README.md", "LICENSE", "MANIFEST.in", "pyproject.toml",
    "setup.ps1", "setup.sh", "tests/measure_play.py", "tests/prepare_prebuilt.py", "tests/run.py", "tests/impact.py",
    "tests/turn.py", "tests/observer_lifecycle.luau", "tests/operation_chunks.luau", "tests/studio_instances.luau",
    "tests/fixtures/api_parity/compare.py", "tests/fixtures/replication/scenarios.py",
    "tc/Cargo.toml", "tc/Cargo.lock", "tools/Cargo.toml", "tools/Cargo.lock",
    "tools/src/bin/luau_check.rs", "tools/src/bin/rbx_query.rs", "tools/src/attributes.rs", "tools/src/scan.rs",
    "tools/src/dom.rs", "tools/src/place.rs", "tools/src/tree.rs", "tools/src/luau_place.rs",
    "tools/src/place_api.luau",
    "tc/src/api.rs", "tc/src/main.rs", "tc/src/protocol.rs", "tc/src/bin/play_test.rs",
    "tc/src/save.rs", "tc/src/save_tests.rs", "tc/src/tests.rs", "tc/src/replication/bridge.luau",
    "tests/test_binaries_140.py", "tests/test_edit_owner.py", "tests/test_mcp.py",
    "tests/test_mcp_130.py", "tests/test_mcp_performance.py", "tests/test_mcp_save.py",
    "tests/test_observer_save.py",
    "tests/test_play_isolation_recovery.py", "tests/test_release_130.py", "tests/test_saved_targets.py",
    "tests/test_shared_observer.py", "tests/test_sw160_bridge.py", "tests/test_sw160_mcp_change.py",
    "tests/test_sw161_bridge_handoff.py", "tests/test_sw161_close_resume.py", "tests/test_sw161_pending_close.py",
    "tests/test_sw161_process_identity.py", "tests/test_transport_recovery.py",
)


def source_paths(*patterns):
    return {p.relative_to(ROOT).as_posix() for pattern in patterns for p in ROOT.glob(pattern) if p.is_file()}


def package_sources():
    return set(PACKAGE_SOURCES) | source_paths("studioworkflow/*.py")


class ReleaseContractTest(unittest.TestCase):
    def test_package_version_and_distributed_instructions(self):
        with (ROOT / "pyproject.toml").open("rb") as stream:
            config = tomllib.load(stream)
        self.assertEqual(config["project"]["version"], __version__)
        self.assertEqual(__version__, prebuilt.__version__)
        self.assertEqual(code_identity()["version"], __version__)
        self.assertEqual(config["project"]["dependencies"], [])
        self.assertIn("studioworkflow*", config["tool"]["setuptools"]["packages"]["find"]["include"])
        data = config["tool"]["setuptools"]["package-data"]["studioworkflow"]
        self.assertCountEqual(data, PACKAGE_DATA)
        # A resource that is not declared works in the checkout and is missing from the wheel.
        resources = {path for path in source_paths("studioworkflow/**/*")
                     if not path.endswith(".py") and "/__pycache__/" not in path}
        self.assertEqual(resources, {f"studioworkflow/{name}" for name in PACKAGE_DATA})
        for resource in ("skill/SKILL.md", "claude/setup.md"):
            self.assertIn("asset_auth", (ROOT / "studioworkflow" / resource).read_text(encoding="utf-8"))

    def test_the_skill_has_a_short_core_and_every_page_is_linked_and_shipped(self):
        folder = ROOT / "studioworkflow/skill"
        core = (folder / "SKILL.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(core.encode("utf-8")), 7168)
        self.assertCountEqual([page.stem for page in (folder / "pages").iterdir()], SKILL_PAGES)
        links = r"\]\(([\w/]+\.md)?(?:#([\w-]+))?\)"
        self.assertCountEqual({name for name, _ in re.findall(links, core) if name},
                              [f"pages/{name}.md" for name in SKILL_PAGES])
        for page in (folder / "pages").iterdir():
            text = page.read_text(encoding="utf-8")
            for name, anchor in re.findall(links, text):
                with self.subTest(page=page.name, link=name, anchor=anchor):
                    target = (page.parent / name).read_text(encoding="utf-8") if name else text
                    headings = {re.sub(r"[^\w -]", "", heading).strip().lower().replace(" ", "-")
                                for heading in re.findall(r"(?m)^#+ (.+)$", target)}
                    self.assertTrue(not anchor or anchor in headings)

    def test_native_packages_and_plugin_match_the_release_without_a_protocol_bump(self):
        for crate in ("tc", "tools", *(("core",) if (ROOT / "core").is_dir() else ())):
            with self.subTest(crate=crate):
                with (ROOT / crate / "Cargo.toml").open("rb") as stream:
                    package = tomllib.load(stream)["package"]
                self.assertEqual(package["name"], f"studioworkflow-{crate}")
                self.assertEqual(package["version"], __version__)
                with (ROOT / crate / "Cargo.lock").open("rb") as stream:
                    locked = tomllib.load(stream)["package"]
                self.assertEqual([p["version"] for p in locked if p["name"] == package["name"]], [__version__])
        observer = (ROOT / "tc/src/main.rs").read_text(encoding="utf-8")
        self.assertIn('const OBSERVER_VERSION: &str = env!("CARGO_PKG_VERSION");', observer)
        self.assertIn('"version": OBSERVER_VERSION', observer)
        plugin = (ROOT / "studioworkflow/observer.luau").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'(?m)^local pluginVersion = "([^"]+)"$', plugin), [__version__])
        self.assertIn("plugin_version = pluginVersion", plugin)
        self.assertEqual(len(re.findall(r"\bprotocol_version\b", plugin)), 3)
        post = re.findall(r"(?ms)^local function post\(.*?^end$", plugin)
        self.assertEqual(len(post), 1)
        self.assertRegex(post[0], r"(?m)^\s*payload\.protocol_version\s*=\s*3\s*$")
        for endpoint in ("/poll", "/disconnect"):
            with self.subTest(endpoint=endpoint):
                payloads = re.findall(r'httpRequest\("' + re.escape(endpoint) + r'",\s*\{([^{}]*)\}', plugin)
                self.assertEqual(len(payloads), 1)
                self.assertRegex(payloads[0], r"(?m)^\s*protocol_version\s*=\s*3,\s*$")

    def test_play_guide_examples_match_both_hosts(self):
        guide = (ROOT / "docs/play-test.md").read_text(encoding="utf-8")
        section = guide.split("## Asset access and player identity\n", 1)[1].split("\n## ", 1)[0]
        examples = re.findall(r"```json\n(.*?)\n```", section, re.S)
        tools = mcp.handle(None, {"method": "tools/list"})["tools"]
        schema = next(t for t in tools if t["name"] == "play_test")["inputSchema"]
        self.assertNotIn("asset_auth", schema.get("required", []))
        self.assertEqual(schema["properties"]["asset_auth"]["enum"], ["studio"])
        self.assertGreaterEqual(len(examples), 2)
        for example in examples:
            request = json.loads(example)
            self.assertEqual(request["asset_auth"], "studio")
            self.assertFalse(request.keys() - schema["properties"].keys())
            options, _ = mcp.play_arguments(request)
            self.assertEqual(options["asset_auth"], "studio")
        commands = [shlex.split(line)[1:] for line in section.splitlines() if line.startswith("studioworkflow ")]
        parsed = [cli.parser().parse_args(command) for command in commands]
        self.assertTrue(all(args.command == "play-test" for args in parsed))
        self.assertTrue(any(args.file and args.asset_auth is None for args in parsed))
        self.assertTrue(any(args.file and args.user == "-2" and args.asset_auth == "studio" for args in parsed))
        self.assertTrue(any(args.source == "saved" and args.place for args in parsed))

    def test_sdist_manifest_includes_guides_and_query_module(self):
        lines = (ROOT / "MANIFEST.in").read_text(encoding="utf-8").splitlines()
        included = {item for line in lines if line.startswith("include ") for item in line.split()[1:]}
        self.assertIn("tools/src/*.rs", included)
        self.assertIn("tc/src/*.rs", included)
        for source in SDIST_GUIDES:
            self.assertIn(source, included)
        for source in SDIST_SOURCES:
            self.assertTrue((ROOT / source).is_file(), source)

    def _assert_sdist_member(self, archive, members, source, expected):
        name = f"studioworkflow-{__version__}/{source}"
        matches = [m for m in members if m.name == name]
        self.assertEqual(len(matches), 1, name)
        member = matches[0]
        self.assertTrue(member.isfile(), name)
        self.assertEqual(member.size, len(expected), name)
        with archive.extractfile(member) as stream:
            digest = hashlib.file_digest(stream, "sha256").digest()
        self.assertEqual(digest, hashlib.sha256(expected).digest(), name)

    def test_sdist_rejects_missing_duplicate_or_linked_sources(self):
        archive = mock.Mock(spec=tarfile.TarFile)
        for source in SDIST_SOURCES:
            name = f"studioworkflow-{__version__}/{source}"
            link = tarfile.TarInfo(name)
            link.type = tarfile.SYMTYPE
            for members in ([], [tarfile.TarInfo(name), tarfile.TarInfo(name)], [link]):
                with self.subTest(source=source, entries=len(members)), self.assertRaises(AssertionError):
                    self._assert_sdist_member(archive, members, source, b"")
        archive.extractfile.assert_not_called()

    def test_sdist_rejects_changed_bytes_even_at_the_same_size(self):
        expected = b"current\n"
        for source in SDIST_SOURCES:
            with self.subTest(source=source):
                archive = mock.Mock(spec=tarfile.TarFile)
                member = tarfile.TarInfo(f"studioworkflow-{__version__}/{source}")
                member.size = len(expected)
                archive.extractfile.side_effect = [io.BytesIO(expected), io.BytesIO(b"changed\n")]
                self._assert_sdist_member(archive, [member], source, expected)
                with self.assertRaises(AssertionError):
                    self._assert_sdist_member(archive, [member], source, expected)

    def test_sdist_matches_rbx_query_sources(self):
        prefix = f"studioworkflow-{__version__}"
        override = os.environ.get("STUDIOWORKFLOW_TEST_SDIST")
        path = Path(override) if override is not None else ROOT / "dist" / f"{prefix}.tar.gz"
        if override is None and not path.exists():
            self.skipTest("Set STUDIOWORKFLOW_TEST_SDIST to the release .tar.gz or build it in dist/")
        with tarfile.open(path, "r:gz") as archive:
            members = archive.getmembers()
            sources = set(SDIST_SOURCES) | package_sources() | source_paths(
                "tests/test*.py", "tc/src/*.rs", "tc/src/replication/*.rs", "tools/src/*.rs", "tools/src/bin/*.rs",
                "core/Cargo.*", "core/src/**/*",
                "tests/fixtures/api_parity/*.luau", "tests/fixtures/replication/*.luau",
            )
            for source in sorted(sources):
                with self.subTest(source=source):
                    self._assert_sdist_member(archive, members, source, (ROOT / source).read_bytes())

    def _assert_wheel_contents(self, archive, sources):
        metadata = f"studioworkflow-{__version__}.dist-info/"
        files = [m for m in archive.infolist() if not m.is_dir()]
        self.assertEqual(sum(m.filename == metadata + "METADATA" for m in files), 1)
        payload = [m for m in files if not m.filename.startswith(metadata)]
        self.assertCountEqual([m.filename for m in payload], sources)
        for member in payload:
            name = member.filename
            self.assertIn(stat.S_IFMT(member.external_attr >> 16), (0, stat.S_IFREG), name)
            expected = (ROOT / name).read_bytes()
            self.assertEqual(member.file_size, len(expected), name)
            with archive.open(member) as stream:
                digest = hashlib.file_digest(stream, "sha256").digest()
            self.assertEqual(digest, hashlib.sha256(expected).digest(), name)

    def test_wheel_rejects_missing_duplicate_linked_or_unexpected_files(self):
        archive = mock.Mock(spec=zipfile.ZipFile)
        metadata = zipfile.ZipInfo(f"studioworkflow-{__version__}.dist-info/METADATA")
        source = "studioworkflow/edit_owner.py"
        module = zipfile.ZipInfo(source)
        link = zipfile.ZipInfo(source)
        module.file_size = link.file_size = (ROOT / source).stat().st_size
        link.external_attr = stat.S_IFLNK << 16
        for case, members in (("missing", []), ("duplicate", [module, module]), ("linked", [link]),
                              ("extra", [module, zipfile.ZipInfo("studioworkflow/stale.py")])):
            archive.infolist.return_value = [metadata, *members]
            with self.subTest(case=case), self.assertRaises(AssertionError):
                self._assert_wheel_contents(archive, {source})
        archive.open.assert_not_called()

    def test_wheel_rejects_changed_bytes_even_at_the_same_size(self):
        archive = mock.Mock(spec=zipfile.ZipFile)
        metadata = zipfile.ZipInfo(f"studioworkflow-{__version__}.dist-info/METADATA")
        for source in ("studioworkflow/edit_owner.py", "studioworkflow/skill/SKILL.md"):
            with self.subTest(source=source):
                expected = (ROOT / source).read_bytes()
                member = zipfile.ZipInfo(source)
                member.file_size = len(expected)
                archive.infolist.return_value = [metadata, member]
                archive.open.side_effect = [io.BytesIO(expected), io.BytesIO(bytes(len(expected)))]
                self._assert_wheel_contents(archive, {source})
                with self.assertRaises(AssertionError):
                    self._assert_wheel_contents(archive, {source})

    def test_wheel_matches_package_sources(self):
        override = os.environ.get("STUDIOWORKFLOW_TEST_WHEEL")
        filename = f"studioworkflow-{__version__}-py3-none-any.whl"
        path = Path(override) if override is not None else ROOT / "dist" / filename
        if override is None and not path.exists():
            self.skipTest("Set STUDIOWORKFLOW_TEST_WHEEL to the release .whl or build it in dist/")
        with zipfile.ZipFile(path) as archive:
            self._assert_wheel_contents(archive, package_sources())

    def test_recording_guide_is_shipped_and_cli_preserves_its_scope(self):
        guide = (ROOT / "docs/recording.md").read_text(encoding="utf-8")
        commands = [shlex.split(line)[1:] for line in guide.splitlines() if line.startswith("studioworkflow ")]
        parsed = [cli.parser().parse_args(command) for command in commands]
        seeds = [a for a in parsed if a.command in ("seed-assets", "seed_assets")]
        self.assertEqual({a.command for a in seeds}, {"seed-assets", "seed_assets"})
        self.assertTrue(all((a.asset_auth or a.asset_account) == "studio" for a in seeds))
        self.assertTrue(any(a.file and not a.source for a in seeds))
        self.assertTrue(any(a.source == "saved" and a.place and not a.file for a in seeds))
        selected = next(a for a in parsed if a.command == "play-test" and a.script)
        examples = [json.loads(body) for body in re.findall(r"```json\n(.*?)\n```", guide, re.S)]
        recording = next(a for a in parsed if a.command == "play-test" and a.steps)
        movie = next(r for r in examples if r.get("steps", [{}])[0].get("capture", {}).get("video"))
        self.assertIsNone(recording.asset_auth)
        self.assertIsNone(recording.asset_account)
        self.assertEqual({"file": recording.file, "mode": recording.mode, "device": recording.device,
                          "steps": json.loads(recording.steps)}, movie)
        overlay = next(r for r in examples if "local_scripts" in r)
        self.assertIsInstance(overlay["local_scripts"], list)
        self.assertEqual((selected.place, selected.script), (overlay["place"], overlay["local_scripts"]))
        self.assertFalse(selected.local_scripts)
        paths = play_inputs.script_paths(selected.script, selected.place)
        self.assertEqual([p.as_posix() for p in paths], selected.script)

    def test_mcp_advertises_preparation_and_rejects_conflicting_asset_options(self):
        tools = mcp.handle(None, {"method": "tools/list"})["tools"]
        schemas = {t["name"]: t["inputSchema"] for t in tools}
        self.assertIn("seed_assets", schemas)
        for name in ("play_test", "seed_assets"):
            self.assertTrue({"file", "source", "asset_auth", "asset_account"} <= schemas[name]["properties"].keys())
        request = {"file": "sample.rbxl", "asset_account": "studio"}
        options, _ = mcp.play_arguments(dict(request))
        self.assertEqual(options["asset_auth"], "studio")
        with self.assertRaises(mcp.ToolError):
            mcp.play_arguments({**request, "asset_auth": "guest"})

    def test_cli_and_mcp_script_selection_exclude_an_unrelated_local_edit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            files = root / "studio" / "demo" / "Files"
            service = files / "ServerScriptService"
            service.mkdir(parents=True)
            (service / "Main.server.luau").touch()
            (service / "Other.server.luau").touch()
            (root / "sample.rbxlx").write_bytes(b'<roblox version="4"></roblox>')
            selected = "ServerScriptService/Main.server.luau"
            args = cli.parser().parse_args(["--root", str(root), "play-test", "--file", "sample.rbxlx",
                                            "--place", "demo", "--script", selected])
            game = SimpleNamespace(root=root, state=root / ".studio-workflow", place=lambda name: name)
            job = SimpleNamespace(wait=lambda seconds: True, result={"ok": True}, error=None)
            with (mock.patch.object(mcp, "Game", return_value=game),
                  mock.patch.object(mcp, "use_workspace_binary"),
                  mock.patch.object(mcp, "start_play", return_value=job) as start):
                cli.play_command(args)
                mcp.start_kiu_play(game, {"file": "sample.rbxlx", "place": "demo", "local_scripts": [selected]})
            self.assertEqual(start.call_count, 2)
            for call in start.call_args_list:
                self.assertEqual(call.args[0].get("local_script_paths"), [selected])
                self.assertEqual(Path(call.args[0]["local_scripts"]), files)
            request = start.call_args.args[0]
            snapshot = Path(play_inputs.snapshot_scripts(request["local_scripts"], root, None,
                                                         request["local_script_paths"]))
            self.assertTrue((snapshot / selected).is_file())
            self.assertFalse((snapshot / "ServerScriptService/Other.server.luau").exists())

    def test_invalid_script_selection_cannot_enable_the_entire_mirror(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "studio" / "demo" / "Files").mkdir(parents=True)
            (root / "sample.rbxlx").write_bytes(b'<roblox version="4"></roblox>')
            game = SimpleNamespace(root=root, state=root / ".studio-workflow", place=lambda name: name)
            with (mock.patch.object(mcp, "use_workspace_binary"),
                  mock.patch.object(mcp, "start_play") as start):
                for selection in ("false", "ServerScriptService/Main.server.luau", 1, {"all": True}):
                    with self.subTest(selection=selection), self.assertRaises(mcp.ToolError):
                        mcp.start_kiu_play(game, {"file": "sample.rbxlx", "place": "demo",
                                                  "local_scripts": selection})
            start.assert_not_called()

    def test_guide_png_plan_has_no_movie_and_keeps_the_ordinary_limit(self):
        guide = (ROOT / "docs/recording.md").read_text(encoding="utf-8")
        section = guide.split("## Choose PNG or MP4\n", 1)[1].split("\n## ", 1)[0]
        png = json.loads(re.search(r"```json\n(.*?)\n```", section, re.S).group(1))
        video_section = guide.split("## Record at 60 fps\n", 1)[1].split("\n## ", 1)[0]
        movie = json.loads(re.search(r"```json\n(.*?)\n```", video_section, re.S).group(1))
        with mock.patch.object(play_video, "encoder", side_effect=AssertionError("no encoder during planning")):
            self.assertIsNone(play_video.plan(png["steps"], playtest.capture_plan(png)))
            png["steps"][0]["times"] = 100
            self.assertEqual(playtest.capture_plan(png)[1][0], 100)
            mixed = dict(movie, steps=[png["steps"][0].copy(), *movie["steps"]])
            clip = play_video.plan(mixed["steps"], playtest.capture_plan(mixed))
            self.assertEqual(clip.total, 160)
            self.assertEqual(clip.frames, tuple(range(101, 161)))
            self.assertEqual(mcp.video_request(mixed)["requested_frames"], 60)
            png["steps"][0]["times"] = 101
            with self.assertRaises(ValueError):
                playtest.capture_plan(png)
            mixed["steps"][0]["times"] = 101
            with self.assertRaises(mcp.ToolError):
                mcp.play_arguments(mixed)

    def test_guide_720p_clips_preserve_duration_and_60_hz_source_requests(self):
        guide = (ROOT / "docs/recording.md").read_text(encoding="utf-8")
        section = guide.split("## Record at 60 fps\n", 1)[1].split("\n## ", 1)[0]
        movies = [json.loads(body) for body in re.findall(r"```json\n(.*?)\n```", section, re.S)]
        self.assertEqual(len(movies), 2)
        for movie, expected in zip(movies, (60, 1296)):
            with self.subTest(frames=expected), mock.patch.object(play_video, "encoder", side_effect=AssertionError):
                self.assertEqual((movie["mode"], movie["device"]), ("play", "1280x720"))
                options, visual = mcp.play_arguments(movie)
                self.assertTrue(visual)
                steps = options["steps"]
                plan = playtest.capture_plan(options)
                self.assertEqual(plan[1][0], expected)
                video = play_video.plan(steps, plan)
                self.assertEqual(video.frames, tuple(range(1, expected + 1)))
                self.assertEqual(video.fps, 60)
                duration = Fraction(expected, 60)
                self.assertEqual(Fraction(str(steps[0]["capture"]["duration"])), duration)
                self.assertEqual(len(video.frames) / video.fps, duration)
                self.assertEqual(play_video.native_steps(steps), [
                    {"capture": {"video": True, "fps": 60, "duration": float(duration)}}
                ])

    def test_frame_count_alternative_and_explicit_source_interval(self):
        for step, frames, rate in (
            ({"capture": {"video": True, "fps": 60}, "times": 60}, 60, 60),
            ({"capture": {"video": True, "fps": 60}, "times": 1296}, 1296, 60),
            ({"capture": {"video": True}, "times": 10, "every": 0.12}, 10, Fraction(25, 3)),
        ):
            request = {"file": "sample.rbxl", "mode": "play", "device": "1280x720", "steps": [step]}
            with self.subTest(step=step):
                video = play_video.plan([step], playtest.capture_plan(request))
                self.assertEqual((len(video.frames), video.fps), (frames, rate))
                self.assertEqual(play_video.native_steps([step]), [step])

    def test_incompatible_video_requests_fail_during_planning(self):
        movie = {"video": True, "fps": 60}
        for step in (
            {"capture": movie, "times": 60, "every": 0.12},
            {"capture": dict(movie, duration=1), "times": 60},
            {"capture": dict(movie, duration=0.125)},
            {"capture": dict(movie, duration=31)},
            {"capture": movie, "times": 1801},
            {"capture": {"duration": 1}},
        ):
            request = {"file": "sample.rbxl", "mode": "play", "device": "1280x720", "steps": [step]}
            with self.subTest(step=step), self.assertRaises(mcp.ToolError):
                mcp.play_arguments(request)

    def test_long_clip_requires_every_tick_including_the_final_interval(self):
        count, start = 1296, 17
        steps = [{"capture": {"video": True, "fps": 60, "duration": 21.6}}]
        request = {"file": "sample.rbxl", "mode": "play", "device": "1280x720", "steps": steps}
        movie = play_video.plan(steps, playtest.capture_plan(request))
        folder = Path("run-12345678")
        paths = [folder / f"frame-{n:03}.png" for n in range(1, count + 1)]
        shots = [{"frame": i + 1, "run": folder.name, "path": str(path), "width": 1280, "height": 720,
                  "video_step": 1, "video_index": i + 1, "simulation_tick": start + i,
                  "game_time": (start + i) / 60} for i, path in enumerate(paths)]
        info = SimpleNamespace(st_mode=stat.S_IFREG, st_size=1000, st_nlink=1)
        visual = dict(mode="play", frames=count, captures=shots, video_fps=60, simulation_hz=60,
                      video_requested=count, video_frames=count, video_intervals=count, sampling_complete=True,
                      png_bytes=count * info.st_size)
        with mock.patch.object(Path, "lstat", return_value=info):
            timing = {}
            files, size = play_video._frames(visual, folder, movie, metrics=timing)
            self.assertEqual((timing["start_tick"], timing["end_tick"]), (start, start + count))
            self.assertEqual((timing["simulation_seconds"], timing["simulation_fps"]), (21.6, 60))
            self.assertEqual(size, (1280, 720))
            self.assertEqual([path for path, _ in files], paths)
            for delta in (-1, 1):
                broken = shots.copy()
                tick = start + 1000 + delta
                broken[1000] = dict(shots[1000], simulation_tick=tick, game_time=tick / 60)
                with self.subTest(delta=delta), self.assertRaises(ValueError):
                    play_video._frames(dict(visual, captures=broken), folder, movie)
            for changed in ({"sampling_complete": False}, {"video_intervals": count - 1}):
                with self.subTest(changed=changed), self.assertRaises(ValueError):
                    play_video._frames({**visual, **changed}, folder, movie)

    def test_long_clip_packet_readers_agree_on_duration_and_reject_a_late_stall(self):
        steps = [{"capture": {"video": True, "fps": 60, "duration": 21.6}}]
        request = {"file": "sample.rbxl", "mode": "play", "device": "1280x720", "steps": steps}
        movie = play_video.plan(steps, playtest.capture_plan(request))
        size = (1280, 720)
        count = 1296
        stream = dict(codec_name="h264", codec_type="video", width=1280, height=720,
                      nb_frames=str(count), duration_ts=count * 256, time_base="1/15360")
        for probe in (True, False):
            for stall in (False, True):
                packets = []
                for i in range(count):
                    tick = (i - 1 if stall and i == 1250 else i) * 256
                    packets.append(dict(dts=tick, pts=tick, duration=256, size="42", flags="__"))
                if probe:
                    text = json.dumps({"streams": [stream], "packets": packets})
                else:
                    text = "#tb 0: 1/15360\n#codec_id 0: h264\n#dimensions 0: 1280x720\n"
                    text += "".join("0, {dts}, {pts}, {duration}, {size}, 0x12345678\n".format(**p) for p in packets)
                with self.subTest(probe=probe, stall=stall):
                    if stall:
                        with self.assertRaises(ValueError):
                            play_video._inspect_packets(text, probe, movie, size, 100_000)
                    else:
                        result = play_video._inspect_packets(text, probe, movie, size, 100_000)
                        self.assertEqual(result["source"], "ffprobe" if probe else "ffmpeg_framecrc")
                        self.assertEqual((result["frames"], result["fps"], result["duration_seconds"]),
                                         (count, 60, 21.6))

    def test_large_preview_keeps_late_failures_and_full_frame_evidence(self):
        shots = [{"frame": n, "comparison": {"status": "pass"}} for n in range(1, 91)]
        shots[88].update(comparison={"status": "inconclusive"}, assets_pending=2)
        full = {"frames": 90, "captures": shots}
        preview = playtest._short_visual(full, Path("run-example"))
        self.assertEqual(preview["comparison_counts"], {"pass": 89, "inconclusive": 1})
        self.assertEqual(preview["missing"]["assets_pending"]["frames"], 1)
        self.assertEqual(preview["captures_omitted"] + len(preview["captures"]), 90)
        self.assertEqual(len(full["captures"]), 90)
        self.assertEqual(full["captures"][88]["comparison"]["status"], "inconclusive")

    def test_stale_workspace_binary_never_sees_the_seed_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / ".studio-workflow").mkdir()
            place = root / "sample.rbxlx"
            place.write_bytes(b'<roblox version="4"></roblox>')
            request = {"file": str(place), "asset_account": "studio"}
            legacy = SimpleNamespace(returncode=1, stdout='{"error":"file is required"}', stderr="")
            with (mock.patch.object(Path, "home", return_value=root),
                  mock.patch.object(playtest, "play_binary", side_effect=AssertionError("unexpected fallback")),
                  mock.patch.object(playtest, "studio_folder", return_value=None),
                  mock.patch.object(playtest.play_process, "run", return_value=legacy) as run,
                  mock.patch.object(playtest, "play_test", side_effect=AssertionError("unexpected Play")),
                  mock.patch.dict(os.environ, {}, clear=True)):
                stale = playtest.workspace_binary(root)
                stale.parent.mkdir(parents=True)
                stale.write_bytes(b"previous workspace copy")
                mcp.use_workspace_binary(root, request)
                with self.assertRaisesRegex(RuntimeError, "seed-assets"):
                    playtest.seed_assets(request)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], [str(stale), "--seed-assets", "--asset-auth", "studio"])
            self.assertNotIn("file", json.loads(run.call_args.kwargs["input"]))
            self.assertNotIn(place.name, run.call_args.kwargs["input"])

    def test_asset_alias_never_opens_a_more_permissive_mode(self):
        self.assertEqual(playtest.asset_options({}), {})
        alias = {"asset_account": "studio"}
        self.assertEqual(playtest.asset_options(alias), {"asset_auth": "studio"})
        for value in (None, False, "guest", "", "Studio", 1, []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                playtest.asset_options({**alias, "asset_auth": value})

    def test_new_pins_cannot_reuse_the_120_play_binary(self):
        old = prebuilt.RELEASES["1.2.0", "windows-x64"]
        self.assertEqual(old.sha256, "095e47f9f0e1d94b5fc9fab606813bda18c478a030250e50b7a56585b7c41725")
        with mock.patch.dict(os.environ, {}, clear=True):
            for target in ("windows-x64", "macos-arm64"):
                with self.subTest(target=target):
                    release = prebuilt.selected(target)
                    if release is None:
                        self.assertNotEqual(target, "windows-x64", "Windows requires the qualified release pins")
                        self.assertNotIn((__version__, target), prebuilt.RELEASES)
                        continue
                    self.assertEqual((release.version, release.target), (__version__, target))
                    self.assertNotEqual(release.sha256, old.sha256)
                    self.assertEqual(set(release.files), set(release.names))
                    for digest in (release.sha256, *release.files.values()):
                        self.assertRegex(digest, r"^[0-9a-f]{64}$")
                    if target == "windows-x64":
                        self.assertNotEqual(release.files["play_test.exe"], old.files["play_test.exe"])

    def test_qualified_windows_archive_and_manifest_match_published_pins(self):
        directory = os.environ.get("STUDIOWORKFLOW_TEST_WINDOWS_RELEASE")
        if directory is None:
            self.skipTest("Set STUDIOWORKFLOW_TEST_WINDOWS_RELEASE to the output of prepare_prebuilt.py")
        folder = Path(directory)
        self.assertTrue(folder.is_absolute())
        self.assertFalse((folder / "INCOMPLETE").exists())
        with mock.patch.dict(os.environ, {}, clear=True):
            release = prebuilt.selected("windows-x64")
        self.assertIsNotNone(release)
        manifest = folder / "manifest.json"
        self.assertLessEqual(prebuilt._stat(manifest).st_size, 8192)
        pin = prebuilt._file_hash(manifest)
        with (folder / "manifest.sha256").open("rb") as stream:
            self.assertEqual(stream.read(128), f"{pin}  manifest.json\n".encode("ascii"))
        self.assertEqual(prebuilt._read_json(manifest, pin), asdict(release))
        archive = folder / release.asset
        self.assertLessEqual(prebuilt._stat(archive).st_size, prebuilt.LIMIT)
        self.assertEqual(prebuilt._file_hash(archive), release.sha256)
        with zipfile.ZipFile(archive) as bundle, tempfile.TemporaryDirectory() as temp:
            texts = ("LICENSE", "THIRD-PARTY-NOTICES.txt")
            self.assertCountEqual(bundle.namelist(), [*release.names, *texts])
            for name in texts:
                self.assertGreater(bundle.getinfo(name).file_size, 0)
            self.assertEqual(prebuilt._extract(bundle, release, Path(temp)), release.files)

    def test_relabelled_windows_archive_and_stale_executables_are_rejected(self):
        old = prebuilt.WINDOWS_150
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "manifest.json"
            data = json.dumps({**asdict(old), "version": __version__}).encode()
            path.write_bytes(data)
            env = {prebuilt.MANIFEST_ENV: str(path), prebuilt.PIN_ENV: hashlib.sha256(data).hexdigest()}
            with mock.patch.object(sys, "prefix", folder), mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, "Cannot reuse the 1.5.0 ZIP"):
                    prebuilt.selected(old.target)
        with mock.patch.dict(os.environ, {}, clear=True):
            release = prebuilt.selected(old.target)
            self.assertIsNotNone(release)
            for name in ("play_test.exe", "studioworkflow-tc.exe"):
                mixed = prebuilt.Manifest(__version__, old.target, release.sha256,
                                          {**release.files, name: old.files[name]})
                with self.subTest(name=name), mock.patch.dict(prebuilt.RELEASES, {(__version__, old.target): mixed}):
                    with self.assertRaisesRegex(ValueError, "Cannot reuse " + re.escape(name)):
                        prebuilt.selected(old.target)

    def test_current_version_rejects_160_archive_and_each_binary_in_both_channels(self):
        old = prebuilt.WINDOWS_160
        target = old.target
        files = {name: hashlib.sha256(b"fixture:" + name.encode()).hexdigest() for name in old.names}
        archive = hashlib.sha256(b"fixture archive").hexdigest()
        cases = [(old.sha256, files, r"Cannot reuse the 1\.6\.0 ZIP")]
        cases.extend((archive, {**files, name: old.files[name]}, "Cannot reuse " + re.escape(name))
                     for name in old.names)
        cases.append((archive, {"play_test.exe": files["play_test.exe"]}, "exactly the four"))
        with (tempfile.TemporaryDirectory() as folder, mock.patch.object(sys, "prefix", folder),
              mock.patch.dict(os.environ, {}, clear=True), mock.patch.dict(prebuilt.RELEASES, {}, clear=True)):
            path = Path(folder).resolve() / "manifest.json"

            def approve_local(candidate):
                data = json.dumps(asdict(candidate)).encode()
                path.write_bytes(data)
                return {prebuilt.MANIFEST_ENV: str(path), prebuilt.PIN_ENV: hashlib.sha256(data).hexdigest()}

            valid = prebuilt.Manifest(__version__, target, archive, files)
            with mock.patch.dict(os.environ, approve_local(valid)):
                self.assertEqual(prebuilt.selected(target), valid)
            for digest, members, message in cases:
                candidate = prebuilt.Manifest(__version__, target, digest, members)
                with (self.subTest(channel="local", case=message),
                      mock.patch.dict(os.environ, approve_local(candidate)),
                      self.assertRaisesRegex(ValueError, message)):
                    prebuilt.selected(target)
                with (self.subTest(channel="published", case=message),
                      mock.patch.dict(prebuilt.RELEASES, {(candidate.version, target): candidate}),
                      self.assertRaisesRegex(ValueError, message)):
                    prebuilt.selected(target)

    def test_approved_old_manifest_is_rejected_even_with_a_correct_digest(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "manifest.json"
            old = prebuilt.RELEASES["1.2.0", "windows-x64"]
            data = json.dumps(asdict(old)).encode()
            path.write_bytes(data)
            env = {prebuilt.MANIFEST_ENV: str(path), prebuilt.PIN_ENV: hashlib.sha256(data).hexdigest()}
            with mock.patch.object(sys, "prefix", folder), mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, "Expected version"):
                    prebuilt.selected(old.target)

    def test_switching_the_launcher_leaves_the_workspace_copy_untouched(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {}, clear=True):
            home = Path(folder).resolve()
            root = home / "Área de teste"
            root.mkdir()
            with mock.patch.object(Path, "home", return_value=home):
                staged = playtest.workspace_binary(root)
                staged.parent.mkdir(parents=True)
                staged.write_bytes(b"previous workspace copy")
                candidate = home / "new venv" / staged.name
                candidate.parent.mkdir()
                candidate.write_bytes(b"candidate")

                def selected():
                    request = {}
                    mcp.use_workspace_binary(root, request)
                    return Path(request.get("_binary") or playtest.play_binary())

                self.assertEqual(selected(), staged)
                with mock.patch.dict(os.environ, {"STUDIOWORKFLOW_PLAY_TEST": str(candidate)}):
                    self.assertEqual(selected(), candidate)
                self.assertEqual(selected(), staged)
                self.assertEqual(staged.read_bytes(), b"previous workspace copy")

    def test_four_cache_hits_leave_an_active_saved_copy_readable(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(packages, "read_key", return_value=None):
            root = Path(folder).resolve()
            game = SimpleNamespace(root=root, state=root / ".studio-workflow",
                                   config={"places": {"demo": {"place_id": 1}}},
                                   cli=mock.Mock(return_value={"latest_version": 7}))
            saved = game.state / "play" / "demo-saved-v7.rbxlx"
            saved.parent.mkdir(parents=True)
            saved.write_bytes(b'<roblox version="4"></roblox>')
            os.utime(saved, (1_700_000_000, 1_700_000_000))
            with play_inputs.saved_copy(saved):
                for _ in range(4):
                    path, origin, download = mcp.saved_place(game, "demo")
                    self.assertEqual(origin["version"], 7)
                    self.assertEqual(path.read_bytes(), saved.read_bytes())
                    self.assertIsNone(download)

    def test_packaged_play_selection_round_trips_across_venvs(self):
        for target, suffix in (("windows-x64", ".exe"), ("macos-arm64", "")):
            with self.subTest(target=target):
                self._switch_environments(target, suffix)

    def _switch_environments(self, target, suffix):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {}, clear=True):
            root = Path(folder).resolve()
            filename = "play_test" + suffix
            pins = {}
            for version in ("1.2.0", __version__):
                payload = version.encode("ascii")
                files = {name + suffix: payload + name.encode("ascii") for name in prebuilt.TOOLS}
                hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
                release = prebuilt.Manifest(version, target, hashlib.sha256(b"zip" + payload).hexdigest(), hashes)
                pins[version, target] = release
                with mock.patch.object(sys, "prefix", str(root / version)):
                    folder_path = prebuilt.directory(release)
                    folder_path.mkdir(parents=True)
                    for name, data in files.items():
                        (folder_path / name).write_bytes(data)
                        if not suffix:
                            (folder_path / name).chmod(0o700)

            with (mock.patch.dict(prebuilt.RELEASES, pins, clear=True),
                  mock.patch.object(prebuilt, "host_target", return_value=target)):
                for version in ("1.2.0", __version__, "1.2.0"):
                    with (mock.patch.object(sys, "prefix", str(root / version)),
                          mock.patch.object(prebuilt, "__version__", version)):
                        tool = prebuilt.installed(filename, fresh=True)
                        self.assertTrue(tool.is_relative_to(root / version))
                        self.assertEqual(tool.read_bytes(), version.encode("ascii") + b"play_test")
