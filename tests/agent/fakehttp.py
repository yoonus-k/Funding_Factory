"""A stand-in for `http.client.HTTPSConnection`, shared by the bus tests.

The transport used to call `urllib.request.urlopen`, and the tests patched that.
It now keeps one pooled connection and speaks `http.client` directly, so the
seam moved down a layer. Patching here rather than in each test keeps the two
bus test files honest about the same contract: a request is a (method, path,
headers, body) tuple, and a response is a status plus a body.
"""

from __future__ import annotations

import json
from typing import Any, Callable


class FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.reason = "OK" if status < 400 else "ERR"
        self.headers: dict[str, str] = {}
        self._body = body

    def read(self) -> bytes:
        return self._body


class Sent:
    """One recorded request, in the shape the assertions want."""

    def __init__(self, method: str, path: str, headers: dict, body: bytes | None):
        self.method = method
        self.path = path
        self.headers = dict(headers)
        self.body = body

    def header_items(self):
        return self.headers.items()

    @property
    def lower_headers(self) -> dict[str, str]:
        return {k.lower(): v for k, v in self.headers.items()}

    def json(self) -> Any:
        return json.loads(self.body.decode()) if self.body else None


class FakeConnection:
    """Records requests and replies from a handler.

    `handler(sent) -> (status, body_bytes)`; raising from it simulates a dead
    link, which is the case the outbox exists for.
    """

    instances: list["FakeConnection"] = []

    def __init__(self, handler: Callable[[Sent], tuple[int, bytes]]) -> None:
        self._handler = handler
        self._pending: FakeResponse | None = None
        self.closed = False
        self.requests = 0

    def request(self, method, url, body=None, headers=None):
        self.requests += 1
        sent = Sent(method, url, headers or {}, body)
        status, payload = self._handler(sent)
        self._pending = FakeResponse(status, payload)

    def getresponse(self) -> FakeResponse:
        assert self._pending is not None, "getresponse before request"
        resp, self._pending = self._pending, None
        return resp

    def close(self) -> None:
        self.closed = True


class SentLog(list):
    """The recorded requests, plus the connections they were made on -- which
    is how "one connection, reused" is asserted."""
    connections: list


def install(monkeypatch, handler: Callable[[Sent], tuple[int, bytes]]) -> SentLog:
    """Patch both connection classes. Returns the log of recorded requests."""
    sent = SentLog()
    made: list[FakeConnection] = []

    def record(s: Sent) -> tuple[int, bytes]:
        sent.append(s)
        return handler(s)

    def factory(*_args, **_kw):
        conn = FakeConnection(record)
        made.append(conn)
        return conn

    monkeypatch.setattr("http.client.HTTPSConnection", factory)
    monkeypatch.setattr("http.client.HTTPConnection", factory)
    sent.connections = made
    return sent


def ok(payload: Any) -> Callable[[Sent], tuple[int, bytes]]:
    """A handler that always answers 200 with `payload` as JSON."""
    def _h(_sent: Sent) -> tuple[int, bytes]:
        return 200, json.dumps(payload).encode()
    return _h
