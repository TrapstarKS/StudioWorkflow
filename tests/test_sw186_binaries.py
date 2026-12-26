import hashlib
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import unittest
from unittest import mock

from studioworkflow import binaries, prebuilt, rbxl, saved_content


class QueryDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for module in (binaries, rbxl):
            self.enterContext(mock.patch.object(module, "REPOSITORY", self.repo))
        self.enterContext(mock.patch.dict(os.environ, {"PATH": ""}, clear=True))
        self.enterContext(mock.patch.object(prebuilt, "installed", return_value=None))
        self.enterContext(mock.patch.object(rbxl.subprocess, "Popen", side_effect=AssertionError("unexpected process")))
        self.tool = self.repo / "tc/target/release" / binaries.file_name("rbx_query")
        self.tool.parent.mkdir(parents=True)
        self.tool.write_bytes(b"reader")
        self.tool.chmod(0o700)
        self.source = self.repo / "tools/src/bin/rbx_query.rs"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"source")
        os.utime(self.source, (1_700_000_000,) * 2)
        os.utime(self.tool, (1_600_000_000,) * 2)

    def test_old_cargo_build_warns_and_remains_available(self):
        with self.assertWarnsRegex(RuntimeWarning, "source_mtime") as warning:
            self.assertEqual(rbxl.query_binary(), self.tool)
        for detail in (str(self.tool), "cargo", "2020-09-13", sys.executable, "venv"):
            self.assertIn(detail, str(warning.warning))
        status = binaries.query_status()
        self.assertIs(status["stale"], True)
        self.assertEqual(status["python"], sys.executable)
        self.assertIn("venv", status["action"])
        self.assertEqual(set(binaries.binary_status()), set(binaries.TC_TOOLS))

    def test_fresh_tools_build_ignores_tc_only_receipt(self):
        (self.tool.parent / binaries.STAMP).write_text(
            json.dumps({"checkout": str(self.repo), "files": {"play_test": "other"}}), encoding="utf-8")
        os.utime(self.tool, (1_800_000_000,) * 2)
        status = binaries.query_status()
        self.assertEqual(status["reason"], "source_mtime")
        self.assertIs(status["stale"], False)

    def test_known_release_digest_beats_old_timestamp(self):
        target = "windows-x64" if os.name == "nt" else "macos-arm64"
        release = mock.Mock(files={self.tool.name: hashlib.sha256(b"reader").hexdigest()})
        with (mock.patch.object(prebuilt, "host_target", return_value=target),
              mock.patch.dict(prebuilt.RELEASES, {(prebuilt.__version__, target): release})):
            self.assertEqual(binaries.query_status()["reason"], "release_hash")
            with mock.patch.object(binaries.warnings, "warn") as warn:
                self.assertEqual(rbxl.query_binary(), self.tool)
                warn.assert_not_called()

    def test_startup_failure_explains_the_observed_reason_without_echoing_the_response(self):
        os.environ["STUDIOWORKFLOW_RBX_QUERY"] = str(self.tool)
        saved = self.repo / "snapshot.rbxl"
        saved.write_bytes(b"<roblox!fixture")
        for output, exit_code, expected in (
                ([], None, "timed out"),
                ([None], 17, "exited before ready (exit 17)"),
                ([None], None, "closed its output"),
                (['{"ready":"UNTRUSTED_OUTPUT"}'], None, "incompatible"),
                (["UNTRUSTED_OUTPUT"], None, "incompatible")):
            reader = object.__new__(rbxl.Server)
            reader.process = mock.Mock()
            reader.process.poll.return_value = exit_code
            reader.lines = queue.Queue()
            for line in output:
                reader.lines.put_nowait(line)
            reader.close = mock.Mock()
            reader.ask = mock.Mock()
            with (self.subTest(output=output, code=exit_code), mock.patch.object(rbxl, "READY_SECONDS", 0),
                  mock.patch.object(rbxl, "Server", return_value=reader), self.assertRaises(RuntimeError) as caught):
                saved_content._inspect_version(saved, [], [], [], [])
            for detail in ("rbx_query --serve", expected, str(self.tool), "override", "STUDIOWORKFLOW_RBX_QUERY"):
                self.assertIn(detail, str(caught.exception))
            self.assertNotIn("UNTRUSTED_OUTPUT", str(caught.exception))
            reader.ask.assert_not_called()
            reader.close.assert_called_once()
