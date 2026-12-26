import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from studioworkflow import binaries, prebuilt, rbxl


class QueryCostTest(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "tools" / "release"
        folder.mkdir(parents=True)
        target = "windows-x64" if os.name == "nt" else "linux-x64"
        files = {name: hashlib.sha256(b"reader").hexdigest() for name in prebuilt.tool_names(target)}
        release = prebuilt.Manifest(prebuilt.__version__, target, "a" * 64, files)
        self.tool = folder / binaries.file_name("rbx_query")
        self.tool.write_bytes(b"reader")
        self.tool.chmod(0o700)
        self.enterContext(mock.patch.dict(os.environ, {"STUDIOWORKFLOW_RBX_QUERY": ""}))
        self.enterContext(mock.patch.object(prebuilt, "host_target", return_value=target))
        self.enterContext(mock.patch.object(prebuilt, "selected", return_value=release))
        self.enterContext(mock.patch.object(prebuilt, "directory", return_value=folder))
        self.digest = self.enterContext(mock.patch.object(prebuilt, "_file_hash", wraps=prebuilt._file_hash))
        self.enterContext(mock.patch.dict(rbxl.SERVER, {"running": None, "without": None}))
        self.enterContext(mock.patch.object(rbxl, "KEEP_OPEN", True))
        self.start = self.enterContext(mock.patch.object(rbxl, "Server", side_effect=self.reader))
        self.once = self.enterContext(mock.patch.object(rbxl.subprocess, "run"))
        self.once.return_value = mock.Mock(returncode=0, stdout='{"nodes":[]}')
        self.query = {"file": "map.rbxl"}

    @staticmethod
    def reader(binary, identity):
        reader = mock.Mock(identity=identity)
        reader.process.poll.return_value = None
        reader.ready.return_value = True
        reader.ask.return_value = {"nodes": []}
        return reader

    def test_reuse_skips_repeat_hashes_but_asks_each_time(self):
        rbxl.rbxl_query(self.query)
        self.assertEqual(self.digest.call_count, 1)
        reader = rbxl.SERVER["running"]
        rbxl.rbxl_query(self.query)
        self.digest.reset_mock()
        reader.ask.return_value = {"nodes": ["changed"]}
        self.assertEqual(rbxl.rbxl_query(self.query), {"nodes": ["changed"]})
        self.digest.assert_not_called()
        self.assertEqual(reader.ask.call_count, 3)
        self.start.assert_called_once()
        self.once.assert_not_called()

    def test_failure_mid_request_rehashes_before_one_off(self):
        rbxl.rbxl_query(self.query)
        rbxl.rbxl_query(self.query)
        self.digest.reset_mock()
        reader = rbxl.SERVER["running"]
        reader.ask.return_value = None
        self.assertEqual(rbxl.rbxl_query(self.query), {"nodes": []})
        reader.close.assert_called_once()
        self.start.assert_called_once()
        self.digest.assert_called_once_with(self.tool)
        self.once.assert_called_once()

    def test_dead_reader_requires_a_fresh_hash_before_restart(self):
        rbxl.rbxl_query(self.query)
        rbxl.rbxl_query(self.query)
        self.digest.reset_mock()
        reader = rbxl.SERVER["running"]
        reader.process.poll.return_value = 1
        rbxl.rbxl_query(self.query)
        self.digest.assert_called_once_with(self.tool)
        reader.close.assert_called_once()
        self.assertEqual(self.start.call_count, 2)
        self.once.assert_not_called()

    def test_changed_package_fails_before_reuse_or_fallback(self):
        rbxl.rbxl_query(self.query)
        rbxl.rbxl_query(self.query)
        reader = rbxl.SERVER["running"]
        self.tool.write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
            rbxl.rbxl_query(self.query)
        self.assertEqual(reader.ask.call_count, 2)
        self.start.assert_called_once()
        self.once.assert_not_called()

    def test_new_override_replaces_reader_even_if_mtime_is_preserved(self):
        os.environ["STUDIOWORKFLOW_RBX_QUERY"] = str(self.tool)
        rbxl.rbxl_query(self.query)
        reader = rbxl.SERVER["running"]
        info = self.tool.stat()
        self.tool.write_bytes(b"replacement")
        os.utime(self.tool, ns=(info.st_atime_ns, info.st_mtime_ns))
        rbxl.rbxl_query(self.query)
        reader.close.assert_called_once()
        self.assertEqual(self.start.call_count, 2)
        self.once.assert_not_called()
