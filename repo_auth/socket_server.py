"""Threaded UNIX socket server with a concurrency limit and a connection deadline.

Part of :mod:`repo_auth.server`: above ``MAX_CONCURRENT`` busy handlers a
request gets 503 without a thread, and a connection is cut after
``REQUEST_DEADLINE`` seconds, against slow-trickle clients.
"""

from __future__ import annotations

import contextlib
import logging
import socket
import socketserver
import threading
from http.server import BaseHTTPRequestHandler
from typing import Any, override

from .store import ExportStore

log = logging.getLogger("repo_auth")

REQUEST_DEADLINE = 10.0  # whole connection, against slow-trickle clients
MAX_CONCURRENT = 32  # handler threads; above this the request gets 503 at once
_BUSY = (
    b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/plain; charset=utf-8\r\n"
    b"Content-Length: 5\r\nCache-Control: no-store\r\nConnection: close\r\n\r\nbusy\n"
)


# What socketserver hands to process_request (a datagram server passes a tuple).
type _Request = socket.socket | tuple[bytes, socket.socket]


class Slots:
    """Counter of busy handler threads; taking a slot never blocks.

    A slot is taken in the accepting thread and released by the handler
    thread, so it cannot be a ``with`` block around one piece of code.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._busy = 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        """Take a slot; False when all are busy."""
        with self._lock:
            if self._busy >= self._limit:
                return False
            self._busy += 1
            return True

    def release(self) -> None:
        """Give a slot back; releasing more than was taken is a bug."""
        with self._lock:
            if self._busy <= 0:
                raise RuntimeError("slot released twice")
            self._busy -= 1


def _stream(request: _Request) -> socket.socket:
    return request if isinstance(request, socket.socket) else request[1]


def _reject_busy(sock: socket.socket) -> None:
    """Answer 503 without a handler thread."""
    with contextlib.suppress(OSError):
        # Read what the client already sent, so closing does not reset the
        # connection before it sees the 503.
        sock.settimeout(0.2)
        sock.recv(65536)
        sock.sendall(_BUSY)


def _abort(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


class LimitedServer(socketserver.ThreadingUnixStreamServer):
    """Threaded UNIX socket server with a concurrency limit and a per-connection deadline."""

    daemon_threads = True
    block_on_close = False

    def __init__(
        self, path: str, handler: type[BaseHTTPRequestHandler], store: ExportStore, realm: str
    ) -> None:
        super().__init__(path, handler)
        self.store = store
        self.realm = realm
        self._slots = Slots(MAX_CONCURRENT)

    @override
    def process_request(self, request: _Request, client_address: Any) -> None:
        if not self._slots.take():
            log.warning("too many concurrent requests (%d), answering 503", MAX_CONCURRENT)
            _reject_busy(_stream(request))
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    @override
    def process_request_thread(self, request: _Request, client_address: Any) -> None:
        deadline = threading.Timer(REQUEST_DEADLINE, _abort, args=(_stream(request),))
        deadline.daemon = True
        deadline.start()
        try:
            super().process_request_thread(request, client_address)
        finally:
            deadline.cancel()
            self._slots.release()
