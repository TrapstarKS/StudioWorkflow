import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

from studioworkflow import prebuilt


class PrebuiltTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = root / prebuilt.ASSET
        self.folder = root / "venv" / "tools"
        self.download = self.enterContext(mock.patch("urllib.request.urlopen"))

    def bundle(self, names):
        with zipfile.ZipFile(self.archive, "w") as bundle:
            for name in names:
                bundle.writestr(name, name.encode())
        data = self.archive.read_bytes()
        self.enterContext(mock.patch.object(prebuilt, "SHA256", hashlib.sha256(data).hexdigest()))
        self.download.return_value = io.BytesIO(data)

    def test_download_only_named_files_and_reuse(self):
        self.bundle((*prebuilt.FILES, "../bad", "extra.exe"))
        prebuilt.install(self.folder)
        self.assertEqual({p.name for p in self.folder.iterdir()}, set(prebuilt.FILES))
        self.assertFalse((self.folder.parent / "bad").exists())
        prebuilt.install(self.folder)
        self.download.assert_called_once_with(prebuilt.URL, timeout=60)

    def test_local_file_without_network(self):
        self.bundle(prebuilt.FILES)
        prebuilt.install(self.folder, self.archive)
        for name in prebuilt.FILES:
            self.assertEqual((self.folder / name).read_bytes(), name.encode())
        self.download.assert_not_called()

    def test_modified_download_is_rejected_before_extracting(self):
        self.bundle(prebuilt.FILES)
        self.download.return_value = io.BytesIO(self.archive.read_bytes() + b"modified")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            prebuilt.install(self.folder)
        self.assertFalse(self.folder.exists())

    def test_missing_member_installs_nothing(self):
        self.bundle(prebuilt.FILES[:-1])
        with self.assertRaises(KeyError):
            prebuilt.install(self.folder)
        self.assertFalse(self.folder.exists())
