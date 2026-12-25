import contextlib
import io
import json
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.request import Request

from studioworkflow import cloud_http, opencloud, packages

URL = "https://example.invalid/read"


def answer(value):
    return contextlib.nullcontext(io.BytesIO(json.dumps(value).encode()))


def refused(status):
    return HTTPError(URL, status, "private", {}, io.BytesIO())


class ConnectionLimit(unittest.TestCase):
    def connect(self, timeout):
        with mock.patch.object(socket, "create_connection") as opened:
            tls = mock.Mock()
            connection = cloud_http._Connection("example.invalid", timeout=timeout, context=tls)
            connection.connect()
        return opened.call_args.args[1], connection, tls.wrap_socket.return_value

    def test_the_connection_has_its_own_limit_and_the_answer_keeps_the_whole_one(self):
        limit, connection, wrapped = self.connect(60)
        self.assertEqual(limit, cloud_http.CONNECT_SECONDS)
        self.assertEqual(connection.timeout, 60)
        wrapped.settimeout.assert_called_once_with(60)
        self.assertEqual(self.connect(2)[0], 2)  # a caller in a hurry keeps its own

    def test_a_failed_connection_leaves_the_whole_limit(self):
        with mock.patch.object(socket, "create_connection", side_effect=TimeoutError):
            connection = cloud_http._Connection("example.invalid", timeout=60, context=mock.Mock())
            with self.assertRaises(TimeoutError):
                connection.connect()
        self.assertEqual(connection.timeout, 60)

    def test_only_a_read_gets_the_short_limit(self):
        for method, limit in (("GET", cloud_http.CONNECT_SECONDS), ("POST", 60), ("PATCH", 60), ("DELETE", 60)):
            with self.subTest(method=method), \
                    mock.patch.object(socket, "create_connection", side_effect=TimeoutError) as opened, \
                    mock.patch.object(cloud_http.urllib.request, "getproxies", return_value={}), \
                    self.assertRaises(URLError):
                cloud_http.urlopen(Request(URL, method=method), timeout=60, context=packages.tls_context())
            self.assertEqual(opened.call_args.args[1], limit)


class SafeRepeats(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        self.now = 0.0
        clock = SimpleNamespace(monotonic=lambda: self.now, time=time.time, sleep=self.sleep)
        self.enterContext(mock.patch.object(packages, "time", clock))
        self.enterContext(mock.patch.object(opencloud, "time", clock))
        for module in (packages, opencloud):
            self.enterContext(mock.patch.object(module, "tls_context"))

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def test_a_read_without_an_answer_is_asked_again(self):
        for failures in ([URLError("timed out")], [refused(503), ConnectionResetError()]):
            with self.subTest(failures=failures), \
                    mock.patch.object(packages, "urlopen", side_effect=[*failures, answer({"ok": 1})]) as opened:
                self.assertEqual(packages.call(Request(URL)), {"ok": 1})
                self.assertEqual(opened.call_count, len(failures) + 1)

    def test_a_refusal_and_a_write_are_final(self):
        for request, failure in ((Request(URL), refused(403)), (Request(URL), refused(429)),
                                 (Request(URL, data=b"{}", method="POST"), refused(503)),
                                 (Request(URL, data=b"{}", method="PATCH"), URLError("reset"))):
            with self.subTest(method=request.get_method(), failure=failure), \
                    mock.patch.object(packages, "urlopen", side_effect=failure) as opened, \
                    self.assertRaises(packages.CloudError):
                packages.call(request)
            opened.assert_called_once()
        self.assertEqual(self.sleeps, [])

    def test_the_repeats_stay_inside_the_time_of_the_call(self):
        def slow(*args, timeout, **kwargs):
            limits.append(timeout)
            self.now += min(timeout, cloud_http.CONNECT_SECONDS)
            raise URLError("timed out")

        for timeout, tries in ((60, 3), (5, 1), (10, 2)):
            limits, began = [], self.now
            with self.subTest(timeout=timeout), mock.patch.object(packages, "urlopen", side_effect=slow), \
                    self.assertRaises(packages.CloudError):
                packages.call(Request(URL), timeout=timeout)
            self.assertEqual((limits[0], len(limits)), (timeout, tries))
            self.assertLessEqual(self.now - began, timeout)

    def open_cloud(self, method, *results):
        cloud = object.__new__(opencloud.OpenCloud)
        cloud.key = "key"
        with mock.patch.object(opencloud, "urlopen", side_effect=results[0] if callable(results[0]) else results) as opened:
            try:
                return cloud.call(method, "/x"), opened.call_count
            except opencloud.CloudError as error:
                return str(error), opened.call_count

    def test_an_open_cloud_write_with_no_clear_answer_is_never_sent_twice(self):
        for method in ("POST", "PATCH", "DELETE"):
            for failure in (refused(500), refused(502), URLError("reset"), TimeoutError()):
                with self.subTest(method=method, failure=failure):
                    said, sent = self.open_cloud(method, failure, answer({"ok": 1}))
                    self.assertEqual(sent, 1)
                    self.assertIn("read it back before sending it again", said)
        # A rate limit turns the request away before it does anything.
        self.assertEqual(self.open_cloud("POST", refused(429), answer({"ok": 1})), ({"ok": 1}, 2))

    def test_an_open_cloud_read_is_asked_once_more(self):
        for failure in (refused(502), URLError("timed out")):
            with self.subTest(failure=failure):
                self.assertEqual(self.open_cloud("GET", failure, answer({"ok": 1})), ({"ok": 1}, 2))
        said, sent = self.open_cloud("GET", URLError("a"), URLError("b"))
        self.assertEqual((said, sent), ("Open Cloud is unreachable. Check connectivity.", 2))

    def test_an_open_cloud_read_stays_inside_one_time_limit(self):
        def slow(seconds, *failures):
            failures = iter(failures)

            def opened(*args, timeout, **kwargs):
                limits.append(timeout)
                self.now += seconds
                raise next(failures)
            return opened

        for seconds, failure, expected in ((60, TimeoutError(), [60]), (20, TimeoutError(), [60, 39]),
                                           (60, refused(503), [60]), (20, refused(503), [60, 39])):
            limits = []
            with self.subTest(seconds=seconds, failure=failure):
                self.open_cloud("GET", slow(seconds, failure, failure))
                self.assertEqual(limits, expected)
        limits = []
        self.open_cloud("POST", slow(40, refused(429), refused(429), refused(500)))
        self.assertEqual(limits, [60, 60, 60])  # a request that was turned away starts over with the whole time


class Redirects(unittest.TestCase):
    """Two real servers: the second one stands for a host that the key was not written for."""
    def setUp(self):
        self.seen = seen = []

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.command, self.path, self.headers.get("x-api-key")))
                target = self.server.targets.get(self.path)
                self.send_response(302 if target else 200)
                if target:
                    self.send_header("Location", target)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = do_POST = do_PATCH = answer

            def log_message(self, *args):
                pass

        self.servers = [HTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
        for server in self.servers:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        mine, other = (f"http://127.0.0.1:{server.server_port}" for server in self.servers)
        self.servers[0].targets = {"/away": f"{other}/stolen", "/moved": f"{mine}/new"}
        self.servers[1].targets = {}
        self.enterContext(mock.patch.object(opencloud, "BASE", mine))
        self.enterContext(mock.patch.object(opencloud, "tls_context", return_value=None))
        self.cloud = object.__new__(opencloud.OpenCloud)
        self.cloud.key = "key"

    def test_the_key_never_reaches_another_host(self):
        with self.assertRaisesRegex(opencloud.CloudError, "returned 302"):
            self.cloud.call("GET", "/away")
        self.assertEqual(self.seen, [("GET", "/away", "key")])
        self.assertEqual(self.cloud.call("GET", "/moved"), {})
        self.assertEqual(self.seen[1:], [("GET", "/moved", "key"), ("GET", "/new", "key")])

    def test_a_redirected_write_is_never_taken_for_done(self):
        for method in ("POST", "PATCH"):
            for path in ("/away", "/moved"):
                self.seen.clear()
                with self.subTest(method=method, path=path), \
                        self.assertRaisesRegex(opencloud.CloudError, "302.*read it back before sending it again"):
                    self.cloud.call(method, path, body={})
                self.assertEqual(self.seen, [(method, path, "key")])


class KeyFile(unittest.TestCase):
    def read(self, data):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "key"
            path.write_bytes(data)
            path.chmod(0o600)
            return packages.read_key(SimpleNamespace(config={"package_api_key_file": str(path)}))

    def test_a_key_that_no_header_takes_is_refused_without_showing_it(self):
        for data in (b"abc123\ndef456", b"abc123 def456", "abc123\u200b".encode(), "abc123".encode("utf-16")):
            with self.subTest(data=data), self.assertRaisesRegex(packages.APIKeyError, "one key and nothing else") as refused:
                self.read(data)
            self.assertNotIn("abc123", str(refused.exception))
        self.assertEqual(self.read(b"\xef\xbb\xbfabc123==\r\n"), "abc123==")


if __name__ == "__main__":
    unittest.main()
