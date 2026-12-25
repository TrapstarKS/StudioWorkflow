"""HTTPS to Roblox with a limit of its own for the connection. A path that drops packets would otherwise hold the first
try for the 21 s that Windows waits, and one more try often takes another path."""

import http.client
import urllib.request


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
        return self.do_open(_Connection, request, context=self.tls)


def urlopen(request, *, timeout, context=None):
    """urllib's urlopen, with the same errors."""
    return urllib.request.build_opener(_Handler(context)).open(request, timeout=timeout)
