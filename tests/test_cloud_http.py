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

from studioworkflow import cloud_http, mcp, opencloud, packages, studio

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

    def test_a_write_without_a_clear_answer_may_have_been_done(self):
        def body(data):
            return contextlib.nullcontext(io.BytesIO(data))

        for method in ("POST", "PATCH", "DELETE"):
            request = Request(URL, data=b"{}", method=method)
            for failure in (refused(302), refused(408), refused(503), URLError("reset"), TimeoutError(), body(b"<html>"), body(b"")):
                with self.subTest(method=method, failure=failure), \
                        mock.patch.object(packages, "urlopen", side_effect=[failure]) as opened, \
                        self.assertRaisesRegex(packages.LostWrite, "before sending it again") as failed:
                    packages.call(request)
                opened.assert_called_once()
                self.assertEqual(failed.exception.details["code"], "delivery_unknown")
                self.assertFalse(failed.exception.retryable)
            for status in (400, 403, 404, 429):
                with self.subTest(method=method, status=status), \
                        mock.patch.object(packages, "urlopen", side_effect=refused(status)), \
                        self.assertRaises(packages.CloudError) as failed:
                    packages.call(request)
                self.assertNotIsInstance(failed.exception, packages.LostWrite)
        for changes_nothing in ({"request": Request(URL)}, {"request": Request(URL, data=b"{}", method="POST"), "lost": None}):
            with mock.patch.object(packages, "urlopen", side_effect=refused(503)), self.assertRaises(packages.CloudError) as failed:
                packages.call(**changes_nothing)
            self.assertNotIsInstance(failed.exception, packages.LostWrite)

    def test_a_place_that_was_sent_is_not_called_unpublished(self):
        for body in ({}, [], {"versionNumber": None}, {"versionNumber": "8"}):
            with self.subTest(body=body), mock.patch.object(packages, "urlopen", return_value=answer(body)), \
                    self.assertRaisesRegex(packages.LostWrite, "may be live"):
                studio.upload_place("key", 9, 1, b"<roblox!")
        with mock.patch.object(packages, "urlopen", return_value=answer({"versionNumber": 8})):
            self.assertEqual(studio.upload_place("key", 9, 1, b"<roblox!"), 8)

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

    def test_a_look_that_hangs_still_hands_over_the_task_of_code_that_runs(self):
        def opened(request, *, timeout, **_):
            sent.append(request.get_method())
            if request.get_method() == "POST":
                return answer({"path": "tasks/9", "state": "PROCESSING"})
            self.now += timeout
            raise URLError("timed out")

        cloud, sent, began = object.__new__(opencloud.OpenCloud), [], self.now
        cloud.key = "key"
        with mock.patch.object(opencloud, "urlopen", side_effect=opened):
            result = cloud.run_luau(1, 2, "code")
        self.assertEqual((result["task"], result["state"], sent.count("POST")), ("tasks/9", "UNKNOWN", 1))
        self.assertLess(self.now - began, 50)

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

    def test_a_server_that_goes_on_running_takes_the_new_key(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "key"
            game = SimpleNamespace(config={"package_api_key_file": str(path)}, root=Path(folder))
            for key in ("old", "new"):
                path.write_text(key)
                path.chmod(0o600)
                self.assertEqual(mcp.Game.cloud(game).key, key)


class CloudAnswers(unittest.TestCase):
    """What a call says when only a part of it is known."""
    def setUp(self):
        self.sent = []
        self.enterContext(mock.patch.object(opencloud, "tls_context"))
        self.enterContext(mock.patch.object(opencloud, "time", mock.Mock(monotonic=lambda: 0.0)))

    def cloud(self, *answers):
        answers = iter(answers)

        def opened(request, **_):
            self.sent.append((request.get_method(), request.full_url.removeprefix(opencloud.BASE), request.data))
            result = next(answers)
            if isinstance(result, Exception):
                raise result
            return contextlib.nullcontext(io.BytesIO(result)) if isinstance(result, bytes) else answer(result)

        self.enterContext(mock.patch.object(opencloud, "urlopen", side_effect=opened))
        cloud = object.__new__(opencloud.OpenCloud)
        cloud.key = "key"
        return cloud

    def test_code_that_was_sent_keeps_its_task_when_a_poll_fails(self):
        cloud = self.cloud({"path": "tasks/9", "state": "PROCESSING"}, refused(500), refused(500))
        result = cloud.run_luau(1, 2, "code")
        self.assertEqual((result["task"], result["state"]), ("tasks/9", "UNKNOWN"))
        self.assertIn("may have run", result["note"])
        self.assertEqual([method for method, *_ in self.sent], ["POST", "GET", "GET"])
        with self.assertRaisesRegex(opencloud.CloudError, "The code may have run"):
            self.cloud({}).run_luau(1, 2, "code")

    def test_an_accepted_change_is_not_a_failure_when_the_look_at_it_is(self):
        result = self.cloud(b"", refused(503), refused(503)).monetization("game-passes", 1, "update", "5", {"price": 3})
        self.assertEqual(result, {"updated": True, "gamePassId": "5", "current_error": "Open Cloud returned 503."})

    def test_a_write_answered_with_a_web_page_is_not_known_to_be_done(self):
        with self.assertRaisesRegex(opencloud.CloudError, "read it back before sending it again") as failed:
            self.cloud(b"<html>").publish_message(1, "topic", "text")
        self.assertFalse(failed.exception.retryable)
        with self.assertRaises(opencloud.CloudError) as failed:
            self.cloud(b"<html>").universe(1)
        self.assertEqual(str(failed.exception), "Open Cloud answered with something else than JSON.")

    def test_a_refusal_gives_the_reason_of_roblox_and_never_the_key(self):
        def denied(status, body):
            return HTTPError(URL, status, "", {}, io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode()))

        for status, body, said in (
                (400, {"code": "INVALID_ARGUMENT", "message": "Name is too long."}, "returned 400: Name is too long."),
                (404, {"errors": [{"code": 3, "message": "No such pass"}]}, "returned 404: No such pass."),
                (400, {"message": "bad header key"}, "returned 400: bad header [key]."),
                (400, {"message": "token: private"}, "returned 400: [redacted]."),
                (400, {"message": 7}, "returned 400."), (400, {"errors": ["x"]}, "returned 400."),
                (400, [], "returned 400."), (400, b"<html>", "returned 400."), (500, {"message": "x"}, "returned 500.")):
            with self.subTest(body=body), self.assertRaises(opencloud.CloudError) as failed:
                self.cloud(*[denied(status, body) for _ in range(2)]).universe(1)
            self.assertEqual(str(failed.exception), f"Open Cloud {said}")

    def test_the_code_of_an_error_tells_a_refusal_from_no_answer(self):
        for failure, code in ((refused(400), "cloud_http_error"), (refused(403), "key_rejected"),
                              (refused(500), "delivery_unknown"), (URLError("reset"), "delivery_unknown")):
            with self.subTest(code=code), self.assertRaises(opencloud.CloudError) as failed:
                self.cloud(failure).publish_message(1, "topic", "text")
            self.assertEqual(failed.exception.details["code"], code)
        self.assertIn("Do not repeat it", failed.exception.details["action"])

    def test_a_name_that_stands_for_its_parent_is_not_sent(self):
        cloud = self.cloud()
        for names in (("S", ".."), ("S", "."), ("..", "k"), ("S", "k", "..")):
            with self.subTest(names=names), self.assertRaisesRegex(opencloud.CloudError, "Nothing was sent"):
                cloud.datastore(1, "delete", *names)
        self.assertEqual(self.sent, [])
        self.cloud(b"").datastore(1, "delete", "S", "../x")
        self.assertEqual(self.sent[0][1], "/cloud/v2/universes/1/data-stores/S/entries/..%2Fx")

    def test_a_number_is_sent_as_given_or_not_at_all(self):
        cloud = self.cloud({}, {}, {})
        for amount in (None, 0, -3.0):
            cloud.datastore(1, "increment", "S", "k", amount=amount)
        self.assertEqual([json.loads(data)["amount"] for *_, data in self.sent], [1, 0, -3])
        self.sent.clear()
        with self.assertRaisesRegex(opencloud.CloudError, "whole number. Nothing was changed"):
            cloud.datastore(1, "increment", "S", "k", amount=2.9)
        for seconds in (0, -5, 0.5):  # without a duration the ban has no end
            with self.subTest(seconds=seconds), self.assertRaisesRegex(opencloud.CloudError, "Nothing was changed"):
                cloud.restrictions(1, "ban", "7", seconds)
        with self.assertRaisesRegex(opencloud.CloudError, "nothing to update"):
            cloud.update_badge("7", {"name": None})
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
