"""Werkzeug server for browser tests that never cuts off the end of a response."""
from __future__ import annotations

import socket

from werkzeug.serving import WSGIRequestHandler
from werkzeug.serving import make_server as _make_server

CLIENT_CLOSE_SECONDS = 5


class LingeringRequestHandler(WSGIRequestHandler):
    """Let the client close first.

    Werkzeug closes the connection right after the last byte. On Windows machines where HTTP traffic
    on 127.0.0.1 is filtered, the end of a large response is then lost now and then: the browser waits
    for the rest of Content-Length and ``load`` never fires. Every response carries
    ``Connection: close``, so a client that has the whole body closes the connection itself.
    """

    def finish(self) -> None:
        try:
            self.wfile.flush()
            self.connection.settimeout(CLIENT_CLOSE_SECONDS)
            while self.connection.recv(65536):
                pass
        except (OSError, ValueError, socket.timeout):
            pass
        super().finish()


def make_server(host, port, app, **options):
    options.setdefault("request_handler", LingeringRequestHandler)
    return _make_server(host, port, app, **options)
