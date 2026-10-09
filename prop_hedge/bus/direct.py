"""Peer-to-peer transport: prop role straight to hedge role, one hop.

Why it exists: on a MARKET entry the critical path is *prop fill detected -> hedge
order sent*, and routing that through the control host doubles the network legs
for no benefit (plan 4.4/6.4). On a $3.15 median stop, 200 ms of avoidable latency
is a few percent of the hedge's whole value.

It does NOT bypass the ledger. Every event still reaches the control host through
the local outbox, drained on its own schedule. What is bypassed is the control host
being *in the way* of a fill.

Stdlib `http.server` on purpose -- one dependency fewer on a Windows box whose job
is to run a terminal. The listener is single-threaded and the handler only enqueues,
so it cannot block on anything slow.

SECURITY: bind to loopback or a private interface. The shared secret is a
convenience against a stray request, not an authentication scheme; this transport
is for two processes that trust each other on the same machine or LAN.
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Empty, Queue
from typing import Callable

from ..events import Event
from ..store import Store

log = logging.getLogger(__name__)
Handler = Callable[[Event], None]


class DirectBus:
    def __init__(self, *, bind: str, peer: str, store: Store, role: str,
                 secret: str = "", timeout: float = 2.0,
                 mirror: "object | None" = None) -> None:
        self.store = store
        self.role = role
        self.peer = peer.rstrip("/") if peer else ""
        self.secret = secret
        self.timeout = timeout
        # The control host still gets everything, just not on the hot path.
        self.mirror = mirror

        self._q: Queue[Event] = Queue()
        host, _, port = bind.partition(":")
        self._server = ThreadingHTTPServer((host, int(port or 8771)),
                                           self._make_handler())
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        name=f"directbus-{role}", daemon=True)
        self._thread.start()
        log.info("direct bus listening on %s, peer=%s", bind, self.peer or "-")

    # ------------------------------------------------------------------ #
    def publish(self, ev: Event) -> bool:
        fresh = self.store.enqueue(ev)
        delivered = self._send(ev) if self.peer else True
        if self.mirror is not None and fresh:
            # Fire-and-forget to the control host. Its failure is irrelevant to
            # whether the hedge gets placed, which is the entire point.
            try:
                self.mirror.publish(ev)
            except Exception as exc:
                log.debug("ledger mirror deferred: %s", exc)
        return delivered

    def drain(self) -> int:
        if self.mirror is None:
            return 0
        try:
            return self.mirror.drain()
        except Exception as exc:
            log.debug("drain deferred: %s", exc)
            return 0

    def poll(self, handler: Handler) -> int:
        n = 0
        while True:
            try:
                ev = self._q.get_nowait()
            except Empty:
                break
            # Dedupe on arrival: at-least-once delivery means a retried POST can
            # land twice, and a replayed fill must never open a second hedge.
            if self.store.enqueue(ev):
                handler(ev)
                n += 1
        return n

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    # ------------------------------------------------------------------ #
    def _send(self, ev: Event) -> bool:
        body = json.dumps({"events": [ev.to_dict()]}).encode()
        req = urllib.request.Request(
            f"{self.peer}/events", data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "X-Direct-Secret": self.secret})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout):
                return True
        except Exception as exc:
            # Queued locally; the peer will catch up when it polls the control
            # host, which is exactly why http stays wired up alongside this.
            log.debug("direct send failed, left in outbox: %s", exc)
            return False

    def _make_handler(self):
        bus = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):                      # noqa: N802
                if bus.secret and self.headers.get("X-Direct-Secret") != bus.secret:
                    self.send_error(403, "bad secret")
                    return
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw)
                    for d in payload.get("events", []):
                        bus._q.put(Event.from_dict(d))
                except Exception as exc:
                    log.error("undecodable direct payload: %s", exc)
                    self.send_error(400, "bad payload")
                    return
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):              # keep stdlib noise out
                pass

        return _H
