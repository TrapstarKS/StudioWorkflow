"""The syntax worker verifies a packaged checker on every lookup without hashing it twice."""

import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import binaries, prebuilt, syntax


class PackagedCheckerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        files = self.root / "studio/main/Files"
        files.mkdir(parents=True)
        (files / "A.luau").write_bytes(b"return 1")
        target = "windows-x64" if os.name == "nt" else "linux-x64"
        hashes = dict.fromkeys(prebuilt.tool_names(target), hashlib.sha256(b"one").hexdigest())
        release = prebuilt.Manifest(prebuilt.__version__, target, "1" * 64, hashes)
        self.enterContext(mock.patch.dict(os.environ, {"STUDIOWORKFLOW_LUAU_CHECK": ""}))
        self.enterContext(mock.patch.object(prebuilt, "selected", return_value=release))
        self.enterContext(mock.patch.object(prebuilt.sys, "prefix", str(self.root)))
        self.enterContext(mock.patch.object(prebuilt, "host_target", return_value=target))
        self.enterContext(mock.patch.object(prebuilt, "READ_BYTES", 64))
        self.tool = prebuilt.directory(release) / binaries.file_name("luau_check")
        self.tool.parent.mkdir(parents=True)
        self.tool.write_bytes(b"one")
        self.tool.chmod(0o700)
        self.worker = syntax._Checker()
        self.enterContext(mock.patch.object(syntax, "_WORKER", self.worker))
        self.enterContext(mock.patch.object(syntax.rbxl, "KEEP_OPEN", True))
        self.enterContext(mock.patch.object(syntax.threading, "Timer"))
        self.enterContext(mock.patch.object(syntax.subprocess, "run", side_effect=AssertionError("unexpected launch")))
        self.server = mock.Mock()
        self.server.line.return_value = {"ready": "luau_check"}
        self.server.process.poll.return_value = None
        self.server.ask.side_effect = lambda request, timeout: {"id": request[0], "checked": 1, "errors": []}
        self.start = self.enterContext(mock.patch.object(syntax.rbxl, "Server", side_effect=self.new_server))
        self.addCleanup(self.worker.close)

    def new_server(self, binary, identity):
        self.server.identity = identity
        return self.server

    def check(self):
        return syntax.check_syntax(self.root, "main")

    def replace_tool(self):
        info = self.tool.stat()
        self.tool.write_bytes(b"two")
        os.utime(self.tool, ns=(info.st_atime_ns, info.st_mtime_ns))

    def test_one_fresh_hash_per_request_plus_an_independent_startup_check(self):
        with (mock.patch.object(prebuilt, "_file_hash", wraps=prebuilt._file_hash) as fresh,
              mock.patch.object(hashlib, "file_digest", wraps=hashlib.file_digest) as startup):
            self.assertTrue(self.check()["ok"])
            self.assertTrue(self.check()["ok"])
            self.assertEqual(fresh.call_args_list, [mock.call(self.tool)] * 2)
            self.assertEqual(startup.call_count, 1)
        self.start.assert_called_once_with(self.tool, (str(self.tool), hashlib.sha256(b"one").digest()))
        self.replace_tool()
        with self.assertRaisesRegex(RuntimeError, "Installed SHA-256 mismatch"):
            self.check()
        self.assertEqual(self.server.ask.call_count, 2)

    def test_replacement_during_startup_discards_the_worker(self):
        def ready(timeout):
            self.replace_tool()
            return {"ready": "luau_check"}

        self.server.line.side_effect = ready
        with self.assertRaisesRegex(RuntimeError, "changed during startup"):
            self.check()
        self.server.close.assert_called_once()
        self.server.ask.assert_not_called()
        self.assertIsNone(self.worker.server)

    def test_neither_a_status_probe_nor_an_override_reports_a_fresh_package_hash(self):
        verified = {}
        self.assertEqual(prebuilt.installed(self.tool.name, verified=verified), self.tool)
        self.assertEqual(verified, {})
        with mock.patch.dict(os.environ, {"STUDIOWORKFLOW_LUAU_CHECK": str(self.tool)}):
            self.assertEqual(syntax.checker_binary(verified=verified), self.tool)
            self.assertEqual(verified, {})
