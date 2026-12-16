"""Edge cases from the security review: the HTTP server on the socket (M1-M4).

Split from ``test_review_cases.py``.
"""

from __future__ import annotations

import contextlib
import os
import socket
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from repo_auth import server as server_mod
from repo_auth import socket_server
from repo_auth.model import render_export
from repo_auth.server import make_server

from .helpers import NOW, TOKEN, basic, entry
from .tempdirs import temp_dir

HEALTHZ = b"GET /healthz HTTP/1.1\r\n\r\n"


def raw_request(path: str, data: bytes, *, timeout: float = 5) -> bytes:
    """Send raw bytes to the socket; everything the server answers until it closes."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(path)
        s.sendall(data)
        chunks = []
        while chunk := s.recv(65536):
            chunks.append(chunk)
        return b"".join(chunks)


def fwd(auth: str | None, uri: str = "/caddy/x", method: str = "GET", extra: str = "") -> bytes:
    """A raw forward_auth request; ``extra`` is appended to the headers as is."""
    lines = [
        f"{method} /auth HTTP/1.1",
        "Host: x",
        "X-Forwarded-Method: GET",
        f"X-Forwarded-Uri: {uri}",
    ]
    if auth:
        lines.append(f"Authorization: {auth}")
    return ("\r\n".join(lines) + "\r\n" + extra + "\r\n").encode()


class ServerHardeningTest(unittest.TestCase):
    """Request smuggling, header injection, slow and too many clients."""

    def setUp(self) -> None:
        """A socket path and an export with one token."""
        self.dir = temp_dir(self)
        self.sock = os.path.join(self.dir, "auth.sock")
        self.export = os.path.join(self.dir, "clients.json")
        Path(self.export).write_bytes(render_export(NOW, [entry()]))

    def start(self, realm: str = "Repo") -> None:
        """Start the server; it is stopped when the test ends."""
        server = make_server(self.sock, self.export, realm)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def test_first_authorization_header_wins_and_head_has_no_body(self) -> None:
        """A second Authorization header is ignored; HEAD gets headers only."""
        self.start()
        good, bad = basic("client-one", TOKEN), basic("client-one", "z" * 43)
        resp = raw_request(self.sock, fwd(good, extra=f"Authorization: {bad}\r\n"))
        self.assertTrue(resp.startswith(b"HTTP/1.1 200"), resp[:40])
        self.assertIn(b"X-Repo-Client: client-one", resp)
        resp = raw_request(self.sock, fwd(bad, method="HEAD", extra=f"Authorization: {good}\r\n"))
        self.assertTrue(resp.startswith(b"HTTP/1.1 401"))
        self.assertTrue(resp.endswith(b"\r\n\r\n"))  # HEAD: no body
        self.assertNotIn(b"X-Repo-", resp)

    def test_body_does_not_become_next_request(self) -> None:
        """A request body is never parsed as a second request."""
        self.start()
        smuggled = b"GET /auth HTTP/1.1\r\nHost: x\r\n\r\n"
        head = fwd(None, extra=f"Content-Length: {len(smuggled)}\r\n").rstrip(b"\r\n")
        resp = raw_request(self.sock, head + b"\r\n\r\n" + smuggled)
        self.assertEqual(resp.count(b"HTTP/1.1 "), 1)
        self.assertIn(b"Connection: close", resp)

    def test_realm_sanitised(self) -> None:
        """Quotes and line breaks in the realm cannot inject headers."""
        self.start('Evil"\r\nX-Injected: 1')
        resp = raw_request(self.sock, fwd(None))
        self.assertNotIn(b"X-Injected: 1\r\n", resp)
        self.assertIn(b'WWW-Authenticate: Basic realm="EvilX-Injected: 1", charset="UTF-8"', resp)

    def test_healthz_reports_degraded(self) -> None:
        """/healthz turns 503 on a broken export while decisions keep working."""
        self.start()
        self.assertTrue(raw_request(self.sock, HEALTHZ).startswith(b"HTTP/1.1 200"))
        Path(self.export).write_bytes(b"{broken")
        self.assertTrue(raw_request(self.sock, HEALTHZ).startswith(b"HTTP/1.1 503"))
        allowed = raw_request(self.sock, fwd(basic("client-one", TOKEN)))
        self.assertTrue(allowed.startswith(b"HTTP/1.1 200"))

    def test_slow_client_is_cut_off(self) -> None:
        """A client trickling bytes within the read timeout is cut at the deadline."""
        with (
            mock.patch.object(socket_server, "REQUEST_DEADLINE", 0.5),
            mock.patch.object(server_mod.Handler, "timeout", 0.3),
        ):
            self.start()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(3)
                s.connect(self.sock)
                start = time.monotonic()
                with contextlib.suppress(OSError):
                    for _ in range(20):
                        s.sendall(b"X")
                        time.sleep(0.2)  # each byte within the per-read timeout
                        if s.recv(1, socket.MSG_DONTWAIT | socket.MSG_PEEK) == b"":
                            break
                self.assertLess(time.monotonic() - start, 2.5)

    def test_concurrency_limit(self) -> None:
        """Above the limit the answer is an immediate 503; freed slots are reused."""
        with mock.patch.object(socket_server, "MAX_CONCURRENT", 2):
            self.start()
            with contextlib.ExitStack() as idle:
                for _ in range(2):
                    s = idle.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                    s.connect(self.sock)
                time.sleep(0.2)
                resp = raw_request(self.sock, fwd(basic("client-one", TOKEN)))
                self.assertTrue(resp.startswith(b"HTTP/1.1 503"), resp[:40])
            time.sleep(0.3)
            resp = raw_request(self.sock, fwd(basic("client-one", TOKEN)))
            self.assertTrue(resp.startswith(b"HTTP/1.1 200"))
