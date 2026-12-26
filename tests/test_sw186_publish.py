import io
import json
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request

from studioworkflow import edit_owner, packages, publication, studio


BUSY = "Save failed. Server is busy. Please try again in a couple minutes."


class PublishRefusal(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(packages, "tls_context"))
        self.opened = self.enterContext(mock.patch.object(packages, "urlopen"))

    def refusal(self, body, status=400):
        stream = io.BytesIO(body) if isinstance(body, bytes) else body
        self.opened.reset_mock()
        self.opened.side_effect = HTTPError("https://example.invalid", status, "private", {}, stream)
        with self.assertRaises(packages.CloudError) as failed:
            studio.upload_place("private", 4, 5, b"<roblox!")
        self.opened.assert_called_once()
        self.assertTrue(stream.closed)
        error = failed.exception
        self.assertEqual(error.status, status)
        self.assertNotIn("private", str(error) + repr(vars(error)))
        return error

    def test_publish_maps_only_the_known_reason_to_a_local_message(self):
        for body in (BUSY.encode(), json.dumps({"message": BUSY + " private"}).encode(),
                     json.dumps({"errors": [{"message": BUSY, "context": "private"}]}).encode()):
            with self.subTest(body=body):
                error = self.refusal(body)
                self.assertEqual(error.code, "publish_server_busy")
                self.assertEqual(error.details["code"], error.code)
                self.assertIn("preview", error.details["action"])
                self.assertIn("server is busy", str(error))
                self.assertFalse(error.retryable)

    def test_unknown_partial_or_unreadable_reasons_keep_the_original_refusal(self):
        class Broken(io.BytesIO):
            def read(self, size=-1):
                raise TimeoutError("private")

        for body in (b"private", b"\xff", b'{"message":', b'{"errors":[null]}', Broken(),
                     json.dumps({"debug": BUSY}).encode(), b"[" * 2000 + b"]" * 2000):
            with self.subTest(body=body):
                self.assertEqual(self.refusal(body).code, "cloud_http_error")

    def test_reads_only_a_bounded_explanation_and_only_for_publish_400(self):
        stream = io.BytesIO(BUSY.encode() + b" " * 20000)
        with mock.patch.object(stream, "read", wraps=stream.read) as read:
            self.assertEqual(self.refusal(stream).code, "cloud_http_error")
            read.assert_called_once_with(8193)
        for status in (408, 503):
            with self.subTest(status=status):
                stream = io.BytesIO(BUSY.encode())
                with mock.patch.object(stream, "read") as read:
                    self.assertIsInstance(self.refusal(stream, status), packages.LostWrite)
                    read.assert_not_called()
        url = "https://example.invalid"
        self.opened.side_effect = HTTPError(url, 400, "private", {}, io.BytesIO(BUSY.encode()))
        with self.assertRaises(packages.CloudError) as refused:
            packages.call(Request(url, method="POST"))
        self.assertEqual(refused.exception.code, "cloud_http_error")

    def test_preview_mentions_only_a_verified_destination_observer(self):
        ws = SimpleNamespace(config={"places": {"from": {"place_id": 1}, "to": {"place_id": 2}}})
        history = {"places": {"to": {"last_publication": None, "last_known_cloud_version": None}}}
        with (mock.patch.object(publication, "payload_diff", return_value={}),
              mock.patch.object(publication, "publication_history", return_value=history),
              mock.patch.object(publication, "record_cloud_version"),
              mock.patch.object(packages, "read_key", return_value="private"),
              mock.patch.object(studio, "universe_of", return_value=4),
              mock.patch.object(studio, "save_status", return_value={"latest_version": 5, "safe_to_close": True}),
              mock.patch.object(studio, "latest_saved_version", return_value=3),
              mock.patch.object(studio, "studio_pids", return_value=[]),
              mock.patch.object(studio, "download_place") as download):
            for view, expected in ((edit_owner.View("ready", edit_owner.OBSERVER), True),
                                   (edit_owner.View("offline", edit_owner.OBSERVER), False),
                                   (edit_owner.View("ready", edit_owner.PLUGIN), False)):
                with self.subTest(view=view), mock.patch.object(edit_owner, "read", return_value=view) as read:
                    result = studio.publish_place(ws, "to", source="from")
                    read.assert_called_once_with(ws, "to")
                    self.assertEqual(result["state"], "dry_run")
                    self.assertEqual("observer" in result["note"], expected)
            download.assert_not_called()
            self.opened.assert_not_called()
