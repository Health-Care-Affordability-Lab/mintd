"""A local HTTP server that answers as a storage endpoint must not: a web page, a server error, a redirect."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


class _Answer(BaseHTTPRequestHandler):
    """Answers every request, GET or HEAD, with the next of ``replies`` (status, headers, body); the last repeats."""

    replies: list[tuple[int, dict[str, str], bytes]] = []

    def _answer(self) -> None:
        status, headers, body = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_HEAD = _answer

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def answering(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., str]]:
    """``answering(*replies)`` starts a local HTTP server that gives them in turn, and returns its URL."""
    monkeypatch.setenv("no_proxy", "*")  # a developer's proxy must not see these
    monkeypatch.setenv("NO_PROXY", "*")
    servers: list[ThreadingHTTPServer] = []

    def start(*replies: tuple[int, dict[str, str], bytes]) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), type("_Replies", (_Answer,), {"replies": list(replies)}))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


#: A captive portal's sign-in page, or a wrong host's home page.
PAGE = (200, {"Content-Type": "text/html"}, b"<html><body>Sign in to the network</body></html>")
