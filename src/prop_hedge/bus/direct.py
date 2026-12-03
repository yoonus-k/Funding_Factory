"""Peer-to-peer transport: prop role straight to hedge role, one hop.

Why it exists: on a MARKET entry the critical path is *prop fill detected -> hedge
order sent*, and routing that through the control host doubles the network legs
for no benefit (plan 4.4/6.4). On a $3.15 median stop, 200 ms of avoidable latency
is a few percent of the hedge's whole value.

It does NOT bypass the ledger, and it does NOT move authority. The control host
still issues the mandate -- K is frozen there, per stage, and two hosts inventing
their own sizing is the failure the mandate pattern exists to prevent -- and every
event still reaches it through the local outbox, drained on its own schedule.
Heartbeats go there too, so the dashboard sees exactly what it sees in online
mode. What local mode moves is the EVENT, off the path between a prop fill and
the hedge order. Nothing else changes.

Mandate fetches and heartbeats are therefore delegated straight to the http
mirror. Without that the hedge role gets no mandate at all and refuses every
trade, and the dashboard shows both agents as dead -- which is what this class
did before it was ever run.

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
from time import monotonic
from typing import Callable

from prop_hedge.core.events import Event
from prop_hedge.core.store import Store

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

        # How often to ask the control host for anything the peer failed to
        # deliver directly. It was a safety net at five seconds -- and then a
        # prop account moved to ANOTHER machine, whose fills can only arrive
        # this way, and every one of them was hedged up to five seconds late.
        self.mirror_poll_seconds = 0.5
        self._last_mirror_poll = 0.0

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
        if ev.ephemeral:
            # State, not a transition. Never queued -- a snapshot replayed after
            # an outage is a confident account of a ticket set that no longer
            # exists, and PairGuard acts on exactly that set. The peer gets it
            # now or not at all; the next one is along in seconds. The control
            # host gets a best-effort copy for the dashboard.
            delivered = self._send(ev) if self.peer else True
            if self.mirror is not None:
                try:
                    self.mirror.publish(ev)
                except Exception as exc:
                    log.debug("snapshot not mirrored: %s", exc)
            return delivered

        # Queue FIRST, then deliver: a crash between the two leaves a queued
        # event rather than a lost one. The queue is also what feeds the ledger
        # -- `drain()` pushes it to the control host on its own schedule, which
        # is the whole point of keeping the host off this path.
        self.store.enqueue(ev)
        return self._send(ev) if self.peer else True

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
            # `note_inbound`, not `enqueue` -- this event ARRIVED, it is not
            # ours to deliver, and putting it in the send queue made the agent
            # post the control host's own events back at it.
            if self.store.note_inbound(ev):
                handler(ev)
                n += 1

        # The catch-up path. A direct send that failed is sitting in the peer's
        # outbox, not in our queue, so draining our own queue can never recover
        # it -- the claim that "the peer will catch up when it polls the control
        # host" was only true if somebody polled, and nothing did. Ask the
        # mirror on a slow clock: rare enough not to be a second hot path, often
        # enough that a dropped loopback POST is not lost.
        if self.mirror is not None and self._mirror_due():
            try:
                n += self.mirror.poll(handler)
            except Exception as exc:
                log.debug("mirror catch-up deferred: %s", exc)
        return n

    def _mirror_due(self) -> bool:
        now = monotonic()
        if now - self._last_mirror_poll < self.mirror_poll_seconds:
            return False
        self._last_mirror_poll = now
        return True

    # -- delegated to the control host ---------------------------------------
    # Authority and monitoring do not move. These are not on the path between a
    # fill and a hedge order, so there is nothing to gain by changing them --
    # and everything to lose: without them the role has no mandate and the
    # dashboard has no heartbeat.
    def fetch_mandate(self, lineage_id: str | None = None):
        if self.mirror is None:
            return None
        return self.mirror.fetch_mandate(lineage_id)

    def match_lineage(self, login, lineage_id=None, node_id=""):
        fn = getattr(self.mirror, "match_lineage", None)
        return fn(login, lineage_id, node_id) if fn else None

    def fetch_mandates(self):
        """**THE WHOLE SET, and this bus was the only one without it.**

        `MandateCache.acquire` asks for the set through `fetch_mandates`
        and falls back to the singular `fetch_mandate` when the bus has
        no such method -- which is right for an old host and wrong here,
        because this bus is not an old host, it is a shortcut to the same
        one. On Local transport the hedge therefore filed exactly ONE
        mandate however many lineages were open, and with two it reported
        "holds no mandate for lineage 2" while the control host was
        serving both perfectly.

        The delegation is the same as `fetch_mandate`'s and for the same
        reason: authority does not move off the control host just because
        the fill takes a shorter path.
        """
        if self.mirror is None:
            return None
        inner = getattr(self.mirror, "fetch_mandates", None)
        if inner is None:
            return None
        return inner()

    def heartbeat(self, payload: dict) -> bool:
        if self.mirror is None:
            return False
        return self.mirror.heartbeat(payload)

    @property
    def last_mandate_reason(self) -> str:
        return getattr(self.mirror, "last_mandate_reason", "")

    @property
    def last_mandate_answered(self) -> bool:
        """**DID THE CONTROL HOST ACTUALLY ANSWER THE LAST MANDATE REQUEST?**

        `MandateCache` distinguishes three things, and the distinction is
        carried entirely by this flag:

          answered + a mandate   -> use it
          answered + no mandate  -> STAND DOWN. The host says there is nothing
                                    open, so the cached K belongs to a lineage
                                    that has ended.
          not answered           -> the host is unreachable. Keep the cached
                                    mandate until its TTL runs out, because a
                                    dropped link is not a settled lineage.

        `_answered()` reads it off the bus with `getattr(..., False)`, and this
        property DID NOT EXIST -- so on the `direct` bus it was the default,
        for ever. `Answer.stand_down` is `answered and mandate is None`, which
        could therefore never be true, and the agent could never stand down:
        it coasted on the dead attempt's K for the full 900-second TTL,
        exactly as it did before `5e6f6bc` was written to stop it. Long enough
        for the operator to reset the demo and start the next challenge, whose
        first trades were then mirrored at the blown attempt's K -- a 2x
        over-hedge, and an over-hedged failure pays out MORE than was sunk,
        which turns blowing up into a profit.

        And both deployed agents run `bus: direct`. The fix was live in the
        code and inert in the deployment.

        The general lesson, worth more than the one line: **a safety behaviour
        proved against one transport is not proved for the deployment.**
        Anything read off a bus with `getattr(..., default)` degrades silently
        to that default on a bus that has not been taught it, and a safety
        flag whose default means "do nothing" degrades in the dangerous
        direction.
        """
        return bool(getattr(self.mirror, "last_mandate_answered", False))

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self.mirror is not None:
            try:
                self.mirror.close()
            except Exception:
                pass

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
