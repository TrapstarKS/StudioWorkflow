"""HTTPS to Roblox with a limit of its own for the connection of a read. A path that drops packets would otherwise hold
the first try for the 21 s that Windows waits, and one more try often takes another path. A write has no other try, so
it keeps the whole time."""

import http.client
import urllib.request
from urllib.parse import urlsplit


CONNECT_SECONDS = 6  # covers the second connection packet, which leaves after 1 to 3 s
READ_PAUSES = (0.5, 1.5)  # seconds before a read that got no answer is asked again


class _Connection(http.client.HTTPSConnection):
    def connect(self):
        whole = self.timeout
        if isinstance(whole, (int, float)):
            self.timeout = min(whole, CONNECT_SECONDS)
        try:
            super().connect()
        finally:
            self.timeout = whole
        if isinstance(whole, (int, float)):
            self.sock.settimeout(whole)


class _Handler(urllib.request.HTTPSHandler):
    def __init__(self, context):
        super().__init__(context=context)
        self.tls = context

    def https_open(self, request):
        connection = _Connection if request.get_method() == "GET" else http.client.HTTPSConnection
        return self.do_open(connection, request, context=self.tls)


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Only a read follows a redirect, and only on its own host. urllib sends the key of the request along to any other
    one, and asks for the new address of a write with a GET, whose answer then passes for that of the write."""

    def redirect_request(self, request, source, code, message, headers, url):
        if request.get_method() != "GET" or urlsplit(url)[:2] != urlsplit(request.full_url)[:2]:
            return None  # the redirect itself is the answer, an HTTPError
        return super().redirect_request(request, source, code, message, headers, url)


def stop_if_cancelled(calls):
    """Asked right before a write leaves, and before each repeat of one that the rate limit turned away."""
    if calls is not None and calls.gave_up():
        error = RuntimeError("Cancelled. Nothing was sent.")
        error.details = {"code": "cancelled", "action": "Ask the user before sending it again.", "state": "cancelled"}
        raise error


def urlopen(request, *, timeout, context=None):
    """urllib's urlopen, with the same errors."""
    return urllib.request.build_opener(_Handler(context), _Redirects).open(request, timeout=timeout)
