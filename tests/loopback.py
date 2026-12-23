"""A local HTTP server for the tests."""

from http.server import ThreadingHTTPServer
from socketserver import TCPServer


class Server(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind also asks for the name of the address, and a Mac waits 35 seconds for that answer.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
